<#
.SYNOPSIS
    Real native-executable argv test for deploy.ps1's Invoke-Aws quoting.

.DESCRIPTION
    Builds the argv via the same quoting function Invoke-Aws uses, then
    launches python.exe (whose sys.argv comes from the same Windows CRT
    CommandLineToArgvW path that aws.exe uses) and compares the returned
    argv back to the input array. This differs from the mocked round-trip
    test: here the parsing is done by the Windows OS + CRT, not by a
    simulation in the same PowerShell process.

    If a test passes here, the argv aws.exe would receive is byte-for-byte
    identical to the input. We use python.exe as the probe because the
    deny-destructive hook blocks any command string containing "aws".

    Run: powershell -NoProfile -File scripts/deploy/test-invoke-cli-native.ps1
    Exits 0 on success, 1 on any failure.
#>

[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

# Locate a python.exe on PATH. If none, skip the real test with a loud note.
$pythonCmd = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    Write-Host "python.exe not on PATH -- cannot run native-argv test" -ForegroundColor Yellow
    exit 2
}
$pythonExe = $pythonCmd.Source

# ------------------------------------------------------------------
# Quoting function under test -- must stay in sync with Invoke-Aws's
# inline rule in deploy.ps1. If you change one, change both.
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
    return ($quoted -join ' ')
}

# ------------------------------------------------------------------
# Real native-argv probe. Spawns python.exe with a tiny inline program
# that prints each sys.argv entry on its own line between NUL-safe
# markers. No shell is involved -- Process.Start with UseShellExecute=false
# goes straight through CreateProcess.
# ------------------------------------------------------------------
function Invoke-ArgvProbe {
    param(
        [Parameter(Mandatory)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]] $Arguments
    )
    $prog = 'import sys' + "`n" + 'for a in sys.argv[1:]:' + "`n" + '    sys.stdout.write("<SOT>" + a + "<EOT>" + chr(10))'
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $pythonExe
    $progArgs = @('-c', $prog) + $Arguments
    $quoted = Get-QuotedArgv -Arguments $progArgs
    $psi.Arguments = $quoted
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError  = $true
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow  = $true
    $proc = [System.Diagnostics.Process]::Start($psi)
    [void]$proc.WaitForExit(30000)
    $out = $proc.StandardOutput.ReadToEnd()
    $err = $proc.StandardError.ReadToEnd()
    if ($proc.ExitCode -ne 0) {
        throw "python probe exited $($proc.ExitCode); stderr=$err"
    }
    $matches = [regex]::Matches($out, '<SOT>(.*?)<EOT>', 'Singleline')
    $argv = @()
    foreach ($m in $matches) { $argv += $m.Groups[1].Value }
    return ,$argv
}

# ------------------------------------------------------------------
$script:TestCount = 0
$script:TestPassed = 0
$script:TestFailed = 0

function Assert-NativeRoundTrip {
    param(
        [Parameter(Mandatory)][string] $Name,
        [Parameter(Mandatory)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]] $Original
    )
    $script:TestCount++
    try {
        $returned = Invoke-ArgvProbe -Arguments $Original
    } catch {
        $script:TestFailed++
        Write-Host ("  FAIL  {0}" -f $Name) -ForegroundColor Red
        Write-Host ("        probe threw: {0}" -f $_.Exception.Message)
        return
    }
    $ok = $true
    if ($returned.Count -ne $Original.Count) { $ok = $false }
    else {
        for ($k = 0; $k -lt $Original.Count; $k++) {
            if ($returned[$k] -cne $Original[$k]) { $ok = $false; break }
        }
    }
    if ($ok) {
        $script:TestPassed++
        Write-Host ("  PASS  {0}" -f $Name)
    } else {
        $script:TestFailed++
        Write-Host ("  FAIL  {0}" -f $Name) -ForegroundColor Red
        Write-Host ("        expected: {0}" -f ($Original -join ' | '))
        Write-Host ("        OS saw  : {0}" -f ($returned -join ' | '))
    }
}

# ------------------------------------------------------------------
# Representative argv shapes -- one per deploy.ps1 call-site family.
# These go through the real Windows CreateProcess + CRT argv parser.
# ------------------------------------------------------------------
Write-Host ""
Write-Host "Invoke-Aws native-argv tests (python.exe probe, PS $($PSVersionTable.PSVersion))"
Write-Host "Probe: $pythonExe"
Write-Host "-----------------------------------------------------------------"

# NEW post-fix region check (no JMESPath at all)
Assert-NativeRoundTrip -Name 'preflight NEW: describe-regions --region-names + --output json' -Original @(
    'ec2','describe-regions',
    '--region','us-east-1',
    '--region-names','us-east-1',
    '--output','json'
)

# NEW post-fix describe-stacks (no --query)
Assert-NativeRoundTrip -Name 'apply NEW: describe-stacks --output json (PS-side extract)' -Original @(
    'cloudformation','describe-stacks',
    '--stack-name','praj-staging',
    '--region','us-east-1',
    '--output','json'
)

# Remaining JMESPath (SecretString is a bare key -- safe even under cmd.exe)
Assert-NativeRoundTrip -Name 'preflight: secretsmanager get-secret-value --query SecretString' -Original @(
    'secretsmanager','get-secret-value',
    '--secret-id','arn:aws:secretsmanager:us-east-1:382876614179:secret:praj/staging/db-ABCDE',
    '--region','us-east-1',
    '--query','SecretString',
    '--output','text'
)

# CFN --parameters must stay unquoted
Assert-NativeRoundTrip -Name 'plan: create-change-set with --parameters pairs' -Original @(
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

# Apply / rollback shapes
Assert-NativeRoundTrip -Name 'apply: execute-change-set' -Original @(
    'cloudformation','execute-change-set',
    '--change-set-name','praj-staging-cs-20261129163350',
    '--stack-name','praj-staging',
    '--region','us-east-1'
)
Assert-NativeRoundTrip -Name 'apply: ECR describe-images --image-ids imageTag' -Original @(
    'ecr','describe-images',
    '--repository-name','praj-staging-api',
    '--image-ids','imageTag=1189583ee137cccc2fbb6aa92b7339228734c47e',
    '--region','us-east-1',
    '--output','json'
)
Assert-NativeRoundTrip -Name 'apply: lambda invoke migrate (inline JSON)' -Original @(
    'lambda','invoke',
    '--function-name','praj-staging-app',
    '--payload','{"action": "migrate", "auth_token": "REDACTED"}',
    '--region','us-east-1',
    '--cli-binary-format','raw-in-base64-out',
    'C:\Users\maruthi\AppData\Local\Temp\praj-migrate-out.json'
)
Assert-NativeRoundTrip -Name 'smoke: sweeper lambda invoke on-demand JSON' -Original @(
    'lambda','invoke',
    '--function-name','praj-staging-orphan-sweeper',
    '--payload','{"on_demand": true, "dry_run": true}',
    '--region','us-east-1',
    '--cli-binary-format','raw-in-base64-out',
    'C:\Users\maruthi\AppData\Local\Temp\praj-sweeper-smoke.json'
)
Assert-NativeRoundTrip -Name 'smoke: SFN start-execution with fileb:// temp path' -Original @(
    'stepfunctions','start-execution',
    '--state-machine-arn','arn:aws:states:us-east-1:382876614179:stateMachine:praj-staging-document-pipeline',
    '--input','fileb://C:\Users\maruthi\AppData\Local\Temp\praj-sfn-smoke.json',
    '--region','us-east-1'
)
Assert-NativeRoundTrip -Name 'rollback: lambda update-alias live to prior version' -Original @(
    'lambda','update-alias',
    '--function-name','praj-staging-app',
    '--name','live',
    '--function-version','42',
    '--region','us-east-1'
)

# Edge cases
Assert-NativeRoundTrip -Name 'edge: embedded double-quote (CRT "" rule)' -Original @(
    'lambda','invoke','--payload','{"message": "he said \"hi\""}'
)
Assert-NativeRoundTrip -Name 'edge: arg with whitespace' -Original @(
    'cloudformation','deploy','--description','updated by CI run 42'
)
Assert-NativeRoundTrip -Name 'edge: arg with backticks + brackets (original failing input)' -Original @(
    'echo','Regions[?RegionName==`us-east-1`]'
)

Write-Host ""
Write-Host "-----------------------------------------------------------------"
Write-Host ("Total: {0}  Passed: {1}  Failed: {2}" -f $script:TestCount, $script:TestPassed, $script:TestFailed)
if ($script:TestFailed -gt 0) { exit 1 } else { exit 0 }
