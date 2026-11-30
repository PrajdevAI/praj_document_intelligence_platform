# In-process regression for DeployH-5 (2026-11-30): CFN parameter-file
# JSON round-trip. The operator-observed failure that motivated this
# test was:
#   Invalid type for Parameters[4].ParameterValue
# on `--parameters PrivateSubnetIds=subnet-a,subnet-b` because the AWS
# CLI shorthand parser splits on the comma. The Invoke-Plan refactor
# switched to `--parameters file://<path>` with a JSON payload. This
# script asserts the three invariants that payload must satisfy.
#
# Invariants under test
# ---------------------
#   1. PS 5.1 `ConvertTo-Json -InputObject` preserves the array wrapper
#      for a multi-element [pscustomobject[]] (single-element unwrap
#      cannot fire because deploy.ps1's $overrides always has >=4 items
#      on the staging path).
#   2. A comma inside a ParameterValue survives the JSON round-trip --
#      the shorthand split-on-comma failure mode cannot recur.
#   3. The on-disk file is UTF-8 without BOM. AWS CLI v2 shorthand calls
#      Python json.load against the file, which rejects a leading
#      ef,bb,bf BOM.
#
# Exit code: 0 on PASS, 1 on any FAIL. Mirrors the convention of the
# sibling test-invoke-cli-* harnesses.
$ErrorActionPreference = 'Stop'

$overrides = @(
    'Env=staging',
    'BringYourOwnDb=true',
    'CreateVpcEndpoints=true',
    'ImageUri=praj-staging-api:deadbeef',
    'PrivateSubnetIds=subnet-aaa,subnet-bbb',
    'ExistingDbClusterEndpoint=db.example',
    'ExistingDbSecretArn=arn:XX:secretsmanager:us-east-1:111:secret:a-xYz',
    'MigrateDbSecretArn=arn:XX:secretsmanager:us-east-1:111:secret:m-xYz',
    'ExistingDbSecurityGroupId=sg-xyz',
    'ExistingDbName=praj_staging'
)

$paramObjects = foreach ($kv in $overrides) {
    $eq = $kv.IndexOf('=')
    [pscustomobject]@{
        ParameterKey   = $kv.Substring(0, $eq)
        ParameterValue = $kv.Substring($eq + 1)
    }
}

$tmp = New-TemporaryFile
try {
    $utf8NoBom = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText(
        $tmp.FullName,
        (ConvertTo-Json -InputObject $paramObjects -Depth 5),
        $utf8NoBom
    )

    $bytes = [System.IO.File]::ReadAllBytes($tmp.FullName)
    $hasBom = ($bytes.Length -ge 3 -and $bytes[0] -eq 239 -and $bytes[1] -eq 187 -and $bytes[2] -eq 191)
    if ($hasBom) { throw 'FAIL: output file has UTF-8 BOM (bytes 0-2 = 239,187,191)' }

    $back = Get-Content $tmp.FullName -Raw | ConvertFrom-Json
    if ($back.Count -ne 10) { throw ('FAIL: expected 10 entries, got ' + $back.Count) }

    $snet = ($back | Where-Object { $_.ParameterKey -eq 'PrivateSubnetIds' }).ParameterValue
    if ($snet -ne 'subnet-aaa,subnet-bbb') {
        throw ("FAIL: PrivateSubnetIds value mangled. got=" + $snet)
    }

    $arn = ($back | Where-Object { $_.ParameterKey -eq 'ExistingDbSecretArn' }).ParameterValue
    if ($arn -notlike '*:secret:a-xYz') {
        throw ("FAIL: ExistingDbSecretArn value mangled. got=" + $arn)
    }

    Write-Host 'PASS: 10 entries round-trip; comma-containing CSV preserved; UTF-8 no-BOM confirmed.'
    exit 0
}
catch {
    Write-Host $_.Exception.Message
    exit 1
}
finally {
    Remove-Item $tmp.FullName -ErrorAction SilentlyContinue
}
