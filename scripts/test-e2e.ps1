<#
.SYNOPSIS
    End-to-end test harness for the Praj Document Intelligence staging pipeline.

.DESCRIPTION
    Uploads documents to the staging IngestBucket, watches the Step Functions
    DocumentPipeline execution to a terminal state, verifies the persist stage
    wrote a row to PostgreSQL, downloads the signed evidence pack from S3,
    and (if a sidecar expected-values file is provided) compares the extracted
    fields to known-correct values. Produces a per-document PASS/FAIL/SKIP
    summary table.

    Supported formats (verified against praj/engines/parsing.py + the
    IngestLambda inline handler in infra/cloudformation/main.yaml):

      .pdf    -- digital or scanned. Routes to Textract async; Bedrock extracts.

    Unsupported (script reports UNSUPPORTED with specific reason, never uploads):

      .png .jpg .jpeg .tiff .tif .bmp
                -- IngestLambda sends non-.pdf keys to the sync branch with
                   mime_type=application/octet-stream; PdfPlumberProvider
                   raises NotSupportedYet. Textract supports images but the
                   routing is PDF-only.
      .xlsx .xls -- no spreadsheet parser registered.
      .csv       -- no CSV parser registered.
      .docx .doc .pptx .txt -- no parsers registered.
      other      -- unknown extension.

.PARAMETER InputPath
    File OR folder. If a file, that single document is tested. If a folder,
    every file inside is tested. If omitted, the script generates synthetic
    PDF fixtures under tests/fixtures/ and uses those as the test set.

.PARAMETER Tenant
    Target tenant_id. Must be an existing row in the tenants table OR be
    creatable by a platform-admin JWT scoped to that id. Default: t-alpha.

.PARAMETER Region
    AWS region. Default: us-east-1.

.PARAMETER PerDocTimeoutMinutes
    Wall-clock budget per document for SFN to reach a terminal state.
    Default: 15 minutes. Cold Textract async + Bedrock + the full stage
    chain typically completes in 1-5 minutes on a small invoice.

.PARAMETER GenerateFixtures
    Force regeneration of synthetic fixtures under tests/fixtures/ before the
    run, even if -InputPath is provided. Useful when the fixture schema or
    the expected-values file has changed.

.PARAMETER Resume
    Skip documents whose SHA-256 appears in the resume log with status=PASS.
    FAIL/SKIP/UNSUPPORTED entries are retried. Resume log is JSON at
    tests/fixtures/.test-e2e-resume.json (gitignored via tests/fixtures/
    not being under source control for ephemeral runs).

.PARAMETER ResumeLogPath
    Override location of the resume log. Default: tests/fixtures/.test-e2e-resume.json.

.EXAMPLE
    .\scripts\test-e2e.ps1

.EXAMPLE
    .\scripts\test-e2e.ps1 -InputPath C:\invoices\november.pdf

.EXAMPLE
    .\scripts\test-e2e.ps1 -InputPath C:\invoices\batch -Resume

.NOTES
    Requirements:
      - Run from the repo root.
      - .venv/Scripts/python.exe present.
      - .deploy/outputs.json present (produced by deploy.ps1).
      - AWS CLI v2 on PATH with credentials resolved for the staging account.
      - IAM: secretsmanager:GetSecretValue on JwtSecretArn,
        s3:PutObject + s3:GetObjectTagging on IngestBucket,
        s3:GetObject + s3:ListBucket on IngestBucket evidence/ prefix,
        states:ListExecutions + states:DescribeExecution on DocumentPipeline,
        lambda:InvokeFunction on AppFunction.

    No application code or infrastructure is modified. State changes are:
    S3 object(s) under uploads/<tenant>/, DB rows (documents/extractions/
    raw_layers/review_tasks) for the target tenant, S3 evidence pack(s) under
    evidence/<tenant>/<doc>/, one Lambda numbered version per apply side-effect.
#>
[CmdletBinding()]
param(
    [string] $InputPath,
    [string] $Tenant = "t-alpha",
    [string] $Region = "us-east-1",
    [int]    $PerDocTimeoutMinutes = 15,
    [switch] $GenerateFixtures,
    [switch] $Resume,
    [string] $ResumeLogPath = "tests/fixtures/.test-e2e-resume.json"
)

$ErrorActionPreference = 'Stop'
$script:StartTime = Get-Date

# =================================================================
# FORMAT SUPPORT TABLE (verified against code as of this commit)
# =================================================================
$script:FormatSupport = @{
    ".pdf"  = @{ Supported = $true;  Path = "pdf-async-textract"; Note = "digital or scanned PDF" }
    ".png"  = @{ Supported = $false; Reason = "IngestLambda routes non-.pdf to sync PdfPlumberProvider which rejects image/* mime. Textract supports PNG but routing is PDF-only." }
    ".jpg"  = @{ Supported = $false; Reason = "see .png" }
    ".jpeg" = @{ Supported = $false; Reason = "see .png" }
    ".tiff" = @{ Supported = $false; Reason = "see .png" }
    ".tif"  = @{ Supported = $false; Reason = "see .png" }
    ".bmp"  = @{ Supported = $false; Reason = "see .png" }
    ".xlsx" = @{ Supported = $false; Reason = "no spreadsheet parser registered in praj.engines.parsing" }
    ".xls"  = @{ Supported = $false; Reason = "see .xlsx" }
    ".csv"  = @{ Supported = $false; Reason = "no CSV parser registered in praj.engines.parsing" }
    ".docx" = @{ Supported = $false; Reason = "no Word parser registered" }
    ".doc"  = @{ Supported = $false; Reason = "see .docx" }
    ".pptx" = @{ Supported = $false; Reason = "no PowerPoint parser registered" }
    ".txt"  = @{ Supported = $false; Reason = "no plaintext parser registered" }
    ".json" = @{ Supported = $false; Reason = "structured input not supported by document pipeline" }
}

function Script:Get-FormatSupport([string]$Path) {
    $ext = [IO.Path]::GetExtension($Path).ToLower()
    if ($script:FormatSupport.ContainsKey($ext)) {
        $v = $script:FormatSupport[$ext].Clone()
        $v.Extension = $ext
        return $v
    }
    return @{ Supported = $false; Reason = "unknown extension '$ext'"; Extension = $ext }
}

# =================================================================
# PREFLIGHT + STACK COORDINATES
# =================================================================
function Script:Invoke-Preflight {
    if (-not (Test-Path .deploy/outputs.json))     { throw "run from repo root; .deploy/outputs.json must exist" }
    if (-not (Test-Path .venv/Scripts/python.exe)) { throw ".venv missing -- rehydrate with: python -m venv .venv ; .venv/Scripts/python -m pip install -r requirements.txt" }
    if (-not (Test-Path praj/access/__init__.py))  { throw "praj/ package missing from CWD" }

    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

    $script:AccountId = (aws --no-cli-pager sts get-caller-identity --query Account --output text)
    if ([string]::IsNullOrEmpty($script:AccountId)) { throw "sts get-caller-identity returned empty; check AWS_PROFILE" }

    $outs = Get-Content .deploy/outputs.json -Raw | ConvertFrom-Json
    foreach ($k in 'FunctionName','IngestBucketName','EvidenceBucketName','DocumentPipelineArn','JwtSecretArn') {
        $v = ($outs | Where-Object { $_.OutputKey -eq $k }).OutputValue
        if ([string]::IsNullOrEmpty($v)) { throw "stack output '$k' missing from .deploy/outputs.json" }
    }
    $script:FnName         = ($outs | Where-Object { $_.OutputKey -eq 'FunctionName' }).OutputValue
    $script:IngestBucket   = ($outs | Where-Object { $_.OutputKey -eq 'IngestBucketName' }).OutputValue
    $script:EvidenceBucket = ($outs | Where-Object { $_.OutputKey -eq 'EvidenceBucketName' }).OutputValue
    $script:SmArn          = ($outs | Where-Object { $_.OutputKey -eq 'DocumentPipelineArn' }).OutputValue
    $script:JwtArn         = ($outs | Where-Object { $_.OutputKey -eq 'JwtSecretArn' }).OutputValue
    $script:PythonExe      = (Resolve-Path .venv/Scripts/python.exe).Path
    $script:Utf8NoBom      = New-Object System.Text.UTF8Encoding $false

    Write-Host "Preflight:" -ForegroundColor Cyan
    "  account  = $($script:AccountId)"
    "  region   = $Region"
    "  fn       = $($script:FnName)"
    "  ingest   = s3://$($script:IngestBucket)"
    "  evidence = s3://$($script:EvidenceBucket)"
    "  sm       = $($script:SmArn)"
    "  tenant   = $Tenant"
}

# =================================================================
# RESUME LOG
# =================================================================
function Script:Read-ResumeLog {
    if (-not (Test-Path $ResumeLogPath)) { return @{} }
    try {
        $raw = Get-Content $ResumeLogPath -Raw
        if ([string]::IsNullOrWhiteSpace($raw)) { return @{} }
        $obj = $raw | ConvertFrom-Json
        $h = @{}
        foreach ($p in $obj.PSObject.Properties) { $h[$p.Name] = $p.Value }
        return $h
    } catch {
        Write-Host "warning: resume log unreadable ($($_.Exception.Message)); starting fresh" -ForegroundColor Yellow
        return @{}
    }
}

function Script:Save-ResumeLog([hashtable]$Log) {
    $dir = Split-Path -Parent $ResumeLogPath
    if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
    ($Log | ConvertTo-Json -Depth 6) | Out-File -FilePath $ResumeLogPath -Encoding utf8
}

# =================================================================
# SYNTHETIC FIXTURE GENERATION (PDF only -- see format table)
# =================================================================
function Script:New-SyntheticFixtures {
    # DeployH-44 (2026-12-04): money literals are SINGLE-quoted. In a
    # double-quoted PowerShell string "$536.25" expands $536 as a (null)
    # variable, so the generated PDFs printed ".25" / ".00" and every
    # monetary value in the staging E2E was truncated at the source.
    # Sidecar key total_due -> total_amount (the canonical schema name).
    $dir = "tests/fixtures"
    New-Item -ItemType Directory -Force -Path $dir | Out-Null

    $fixtures = @(
        @{
            Pdf      = Join-Path $dir "e2e_invoice_a.pdf"
            Expected = Join-Path $dir "e2e_invoice_a.expected.json"
            Lines    = @(
                @(60, 750, "INVOICE", 20),
                @(60, 720, "Acme Widgets LLC", 14),
                @(60, 705, "123 Main St", 10),
                @(60, 692, "Springfield, IL 62701", 10),
                @(380, 720, "Invoice #: INV-E2E-001", 10),
                @(380, 705, "Date: 2026-12-01", 10),
                @(380, 692, "Due Date: 2026-12-31", 10),
                @(60, 630, "Bill To: Beta Corp", 10),
                @(60, 540, "Description", 10), @(320, 540, "Qty", 10), @(380, 540, "Unit Price", 10), @(480, 540, "Amount", 10),
                @(60, 520, "Widget Model A", 10), @(320, 520, "10", 10), @(380, 520, '$15.00', 10), @(480, 520, '$150.00', 10),
                @(60, 505, "Widget Model B", 10), @(320, 505, "5", 10),  @(380, 505, '$32.00', 10), @(480, 505, '$160.00', 10),
                @(60, 490, "Support (1 hour)", 10), @(320, 490, "2", 10), @(380, 490, '$95.00', 10), @(480, 490, '$190.00', 10),
                @(380, 440, "Subtotal:", 10), @(480, 440, '$500.00', 10),
                @(380, 425, "Tax (7.25%):", 10), @(480, 425, '$36.25', 10),
                @(380, 410, "Total Due:", 11), @(480, 410, '$536.25', 11)
            )
            ExpectedBody = @{
                kind   = "invoice"
                fields = @{
                    vendor_name    = "Acme Widgets LLC"
                    invoice_number = "INV-E2E-001"
                    invoice_date   = "2026-12-01"
                    total_amount   = "536.25"
                }
                match_rules = @{
                    vendor_name    = "contains"
                    invoice_number = "contains"
                    invoice_date   = "contains"
                    total_amount   = "contains"
                }
            }
        },
        @{
            Pdf      = Join-Path $dir "e2e_invoice_b.pdf"
            Expected = Join-Path $dir "e2e_invoice_b.expected.json"
            Lines    = @(
                @(60, 750, "INVOICE", 20),
                @(60, 720, "Globex Fabrication Co", 14),
                @(60, 705, "789 Market Pkwy", 10),
                @(60, 692, "Austin, TX 78701", 10),
                @(380, 720, "Invoice #: INV-E2E-002", 10),
                @(380, 705, "Date: 2026-12-05", 10),
                @(380, 692, "Due Date: 2027-01-04", 10),
                @(60, 630, "Bill To: Delta Industries", 10),
                @(60, 540, "Description", 10), @(320, 540, "Qty", 10), @(380, 540, "Unit Price", 10), @(480, 540, "Amount", 10),
                @(60, 520, "Steel Bracket (B-200)", 10), @(320, 520, "25", 10), @(380, 520, '$40.00', 10), @(480, 520, '$1000.00', 10),
                @(60, 505, "Mounting Kit", 10), @(320, 505, "25", 10), @(380, 505, '$8.00', 10), @(480, 505, '$200.00', 10),
                @(380, 440, "Subtotal:", 10), @(480, 440, '$1200.00', 10),
                @(380, 425, "Tax (8.25%):", 10), @(480, 425, '$99.00', 10),
                @(380, 410, "Total Due:", 11), @(480, 410, '$1299.00', 11)
            )
            ExpectedBody = @{
                kind   = "invoice"
                fields = @{
                    vendor_name    = "Globex Fabrication Co"
                    invoice_number = "INV-E2E-002"
                    invoice_date   = "2026-12-05"
                    total_amount   = "1299.00"
                }
                match_rules = @{
                    vendor_name    = "contains"
                    invoice_number = "contains"
                    invoice_date   = "contains"
                    total_amount   = "contains"
                }
            }
        }
    )

    $pyGen = @'
import hashlib, json, sys
from pathlib import Path

OUT = Path(sys.argv[1])
# DeployH-E2E-1 (2026-12-01): LINES comes via a JSON TEMPFILE path
# on argv, not an inline JSON string. PowerShell 5.1's `& native.exe`
# argv passing strips internal double quotes from JSON strings, so
# `json.loads(sys.argv[2])` on an inline arg saw `[{value:[...]...}`
# (quotes gone) and failed with "Expecting property name enclosed in
# double quotes: line 1 column 3". Passing a file path is a single
# unambiguous argv token.
LINES = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))

def esc(t):
    # Raw strings silence Python 3.12+ SyntaxWarning on '\(' / '\)'
    # (unrecognized escape sequence). Replacement semantics unchanged:
    # match one literal "\" / "(" / ")" and emit two-char "\\" / "\(" / "\)".
    return t.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")

content = "\n".join(
    f"BT /F1 {sz} Tf {x} {y} Td ({esc(t)}) Tj ET"
    for (x, y, t, sz) in LINES
).encode("latin-1")

objects = [
    b"<< /Type /Catalog /Pages 2 0 R >>",
    b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
     b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"),
    (b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + content + b"\nendstream"),
    (b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"),
]

body = bytearray(b"%PDF-1.4\n")
body += bytes([ord('%'), 0xE2, 0xE3, 0xCF, 0xD3, ord('\n')])
offsets = [0]
for i, obj in enumerate(objects, start=1):
    offsets.append(len(body))
    body += f"{i} 0 obj\n".encode("ascii")
    body += obj
    body += b"\nendobj\n"
xref_offset = len(body)
body += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
body += b"0000000000 65535 f \n"
for off in offsets[1:]:
    body += f"{off:010d} 00000 n \n".encode("ascii")
body += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n").encode("ascii")

pdf_bytes = bytes(body)
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_bytes(pdf_bytes)
print(f"{OUT.stat().st_size} {hashlib.sha256(pdf_bytes).hexdigest()}")
'@
    $pyFile = New-TemporaryFile
    try {
        [System.IO.File]::WriteAllText($pyFile.FullName, $pyGen, $script:Utf8NoBom)
        foreach ($f in $fixtures) {
            # DeployH-E2E-1 (2026-12-01): pipeline `$f.Lines | ConvertTo-Json`
            # on PS 5.1 wraps each nested object[] as {"value":[...],"Count":N}
            # because pipeline enumeration of outer array hands each inner
            # array to ConvertTo-Json as a single top-level object. Using
            # -InputObject bypasses the pipeline so the serializer sees the
            # 2D array as-is and emits [[...],[...]].
            $linesJson = ConvertTo-Json -InputObject $f.Lines -Compress -Depth 4
            $linesFile = New-TemporaryFile
            try {
                [System.IO.File]::WriteAllText($linesFile.FullName, $linesJson, $script:Utf8NoBom)
                $out = & $script:PythonExe $pyFile.FullName $f.Pdf $linesFile.FullName 2>&1
                if ($LASTEXITCODE -ne 0) { throw "fixture generation failed for $($f.Pdf): $out" }
                ($f.ExpectedBody | ConvertTo-Json -Depth 6) | Out-File -FilePath $f.Expected -Encoding utf8
                Write-Host "  fixture: $($f.Pdf) ($out)" -ForegroundColor DarkGray
            } finally {
                if ($linesFile -and (Test-Path $linesFile.FullName)) {
                    Remove-Item $linesFile.FullName -Force -ErrorAction SilentlyContinue
                }
            }
        }
    } finally {
        if ($pyFile -and (Test-Path $pyFile.FullName)) {
            Remove-Item $pyFile.FullName -Force -ErrorAction SilentlyContinue
        }
    }
}

# =================================================================
# CREDENTIAL HELPERS
# =================================================================
function Script:Get-JwtSecureString {
    $plain = (aws --no-cli-pager secretsmanager get-secret-value --secret-id $script:JwtArn `
                  --region $Region --query SecretString --output text | ConvertFrom-Json).jwt_secret
    $sec = ConvertTo-SecureString -String $plain -AsPlainText -Force
    Remove-Variable plain -Force -ErrorAction SilentlyContinue
    [GC]::Collect()
    return $sec
}

$script:MintScript = @'
import os, sys
_cwd = os.getcwd()
if os.path.isdir(os.path.join(_cwd, "praj")):
    sys.path.insert(0, _cwd)
secret = sys.stdin.read().rstrip("\r\n")
os.environ["PRAJ_JWT_SECRET"] = secret
os.environ["PRAJ_DB_URL"]     = "sqlite:///:memory:"
os.environ["PRAJ_ENV"]        = "dev"
import praj.config
praj.config.get_settings.cache_clear()
from praj.access import issue_token
print(issue_token(sys.argv[1], sys.argv[2], role=sys.argv[3], ttl_minutes=int(sys.argv[4])))
'@

function Script:New-OperatorJwt {
    param(
        [Parameter(Mandatory)] [string] $TenantId,
        [Parameter(Mandatory)] [string] $UserId,
        [Parameter(Mandatory)] [string] $Role,
        [int] $TtlMinutes = 30,
        [Parameter(Mandatory)] [System.Security.SecureString] $Secret
    )
    $scriptFile = New-TemporaryFile
    [void]$script:AllTmp.Add($scriptFile)
    try {
        [System.IO.File]::WriteAllText($scriptFile.FullName, $script:MintScript, $script:Utf8NoBom)
        $prev = $OutputEncoding
        $OutputEncoding = New-Object System.Text.UTF8Encoding $false
        $cred = New-Object System.Net.NetworkCredential('', $Secret)
        try {
            $raw = $cred.Password | & $script:PythonExe $scriptFile.FullName $TenantId $UserId $Role $TtlMinutes 2>&1
            if ($LASTEXITCODE -ne 0) { throw "mint failed (exit=$LASTEXITCODE): $raw" }
            return ([string]$raw).Trim()
        } finally {
            $cred = $null
            $OutputEncoding = $prev
            [GC]::Collect()
        }
    } finally {
        if (Test-Path $scriptFile.FullName) {
            Remove-Item $scriptFile.FullName -Force -ErrorAction SilentlyContinue
        }
    }
}

# =================================================================
# LAMBDA DIRECT INVOKE (crafted API Gateway v2 event)
# =================================================================
function Script:Invoke-LambdaDirect {
    param(
        [Parameter(Mandatory)] [string] $Method,
        [Parameter(Mandatory)] [string] $Path,
        [string] $Query,
        [string] $Bearer,
        [byte[]] $BodyBytes,
        [string] $ContentType,
        [int]    $TimeoutSec = 90
    )
    $nowUtc = (Get-Date).ToUniversalTime()
    $hdrs = [ordered]@{ accept = "application/json"; host = "direct-invoke.local" }
    if ($Bearer)      { $hdrs["authorization"] = "Bearer $Bearer" }
    if ($ContentType) { $hdrs["content-type"]  = $ContentType }

    $evt = [ordered]@{
        version = "2.0"
        routeKey = "$Method $Path"
        rawPath = $Path
        rawQueryString = $Query
        headers = $hdrs
        requestContext = [ordered]@{
            accountId = $script:AccountId
            apiId = "direct-invoke"
            domainName = "direct-invoke.local"
            http = [ordered]@{ method=$Method; path=$Path; protocol="HTTP/1.1"; sourceIp="127.0.0.1"; userAgent="test-e2e" }
            requestId = "test-e2e-$([Guid]::NewGuid().ToString('N').Substring(0, 16))"
            routeKey = "$Method $Path"
            stage = '$default'
            time = $nowUtc.ToString("o")
            timeEpoch = [int64](($nowUtc - (Get-Date '1970-01-01Z')).TotalMilliseconds)
        }
        isBase64Encoded = $false
    }
    if ($BodyBytes) {
        $evt.body = [Convert]::ToBase64String($BodyBytes)
        $evt.isBase64Encoded = $true
    }

    $pf = New-TemporaryFile; [void]$script:AllTmp.Add($pf)
    $rf = New-TemporaryFile; [void]$script:AllTmp.Add($rf)
    try {
        [System.IO.File]::WriteAllText($pf.FullName, ($evt | ConvertTo-Json -Compress -Depth 10), $script:Utf8NoBom)
        aws --no-cli-pager lambda invoke `
            --function-name $script:FnName `
            --payload ("file://" + $pf.FullName) `
            --cli-binary-format raw-in-base64-out `
            --cli-read-timeout $TimeoutSec `
            --region $Region `
            $rf.FullName | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "lambda invoke failed (exit=$LASTEXITCODE)" }
        $resp = Get-Content $rf.FullName -Raw | ConvertFrom-Json
        $body = $null
        if ($resp.body) {
            $raw = if ($resp.isBase64Encoded) {
                [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($resp.body))
            } else { $resp.body }
            try { $body = $raw | ConvertFrom-Json } catch { $body = $raw }
        }
        return [pscustomobject]@{
            StatusCode    = [int]$resp.statusCode
            Body          = $body
            FunctionError = $resp.FunctionError
        }
    } finally {
        foreach ($f in @($pf, $rf)) {
            if ($f -and (Test-Path $f.FullName)) { Remove-Item $f.FullName -Force -ErrorAction SilentlyContinue }
        }
    }
}

# =================================================================
# TENANT CHECK (idempotent upsert via direct invoke)
# =================================================================
function Script:Confirm-Tenant([string]$TenantId, [System.Security.SecureString]$Secret) {
    $adminTok = Script:New-OperatorJwt -TenantId $TenantId -UserId "$TenantId-admin" -Role 'platform-admin' -TtlMinutes 15 -Secret $Secret
    $body = @{ id = $TenantId; name = "e2e harness ($TenantId)"; allowed_inference_profiles = @{} } | ConvertTo-Json -Compress
    $bytes = $script:Utf8NoBom.GetBytes($body)
    $r = Script:Invoke-LambdaDirect -Method 'POST' -Path '/admin/tenants' -Bearer $adminTok -BodyBytes $bytes -ContentType 'application/json'
    Remove-Variable adminTok -Force -ErrorAction SilentlyContinue
    if ($r.StatusCode -ne 200) {
        throw "tenant upsert failed HTTP $($r.StatusCode): $($r.Body | ConvertTo-Json -Compress)"
    }
    Write-Host "  tenant '$TenantId': OK" -ForegroundColor DarkGray
}

# =================================================================
# S3 UPLOAD + TAG VERIFY
# =================================================================
function Script:Invoke-S3Upload([string]$FilePath, [string]$TenantId) {
    $sha256 = (Get-FileHash $FilePath -Algorithm SHA256).Hash.ToLower()
    $leaf = [IO.Path]::GetFileNameWithoutExtension($FilePath)
    $uploadKey = "uploads/$TenantId/e2e-$($sha256.Substring(0, 12))-$leaf.pdf"
    $uploadStart = (Get-Date).ToUniversalTime()

    $taggingVal = "prajai%3Atenant=$TenantId"
    aws --no-cli-pager s3api put-object `
        --bucket $script:IngestBucket `
        --key    $uploadKey `
        --body   $FilePath `
        --content-type "application/pdf" `
        --tagging $taggingVal `
        --region $Region | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "s3 put-object failed exit=$LASTEXITCODE" }

    $tagResp = aws --no-cli-pager s3api get-object-tagging `
        --bucket $script:IngestBucket --key $uploadKey --region $Region --output json | ConvertFrom-Json
    $tag = @($tagResp.TagSet | Where-Object { $_.Key -eq 'prajai:tenant' })
    if ($tag.Count -ne 1 -or $tag[0].Value -ne $TenantId) {
        throw "prajai:tenant tag mismatch: want '$TenantId', got '$($tag -join ',')'"
    }

    return [pscustomobject]@{
        Sha256      = $sha256
        UploadKey   = $uploadKey
        UploadStart = $uploadStart
        SourceUri   = "s3://$($script:IngestBucket)/$uploadKey"
    }
}

# =================================================================
# SFN POLL
# =================================================================
function Script:Find-SfnExecution([string]$SourceUri, [DateTime]$UploadStartUtc, [int]$FindTimeoutSec = 120) {
    $deadline = (Get-Date).AddSeconds($FindTimeoutSec)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 5
        $list = aws --no-cli-pager stepfunctions list-executions `
            --state-machine-arn $script:SmArn `
            --max-items 20 `
            --region $Region `
            --output json 2>&1 | ConvertFrom-Json
        foreach ($e in @($list.executions)) {
            $started = $null
            try {
                if ($e.startDate -is [double] -or $e.startDate -is [int] -or $e.startDate -is [long]) {
                    $started = ([DateTime]'1970-01-01Z').AddSeconds([double]$e.startDate).ToUniversalTime()
                } else {
                    $started = [DateTime]::Parse([string]$e.startDate).ToUniversalTime()
                }
            } catch { continue }
            if ($started -gt $UploadStartUtc) {
                $d = aws --no-cli-pager stepfunctions describe-execution `
                    --execution-arn $e.executionArn --region $Region --output json | ConvertFrom-Json
                $inp = $null
                try { $inp = $d.input | ConvertFrom-Json } catch { }
                if ($inp -and $inp.source_uri -eq $SourceUri) {
                    return [pscustomobject]@{
                        ExecutionArn = $e.executionArn
                        DocumentId   = $inp.document_id
                        TenantId     = $inp.tenant_id
                        StartedUtc   = $started
                    }
                }
            }
        }
    }
    return $null
}

function Script:Wait-SfnTerminal([string]$ExecutionArn, [int]$TimeoutMinutes) {
    $terminal = @('SUCCEEDED','FAILED','TIMED_OUT','ABORTED')
    $pollDead = (Get-Date).AddMinutes($TimeoutMinutes)
    $last = ""
    $desc = $null
    while ((Get-Date) -lt $pollDead) {
        $desc = aws --no-cli-pager stepfunctions describe-execution `
            --execution-arn $ExecutionArn --region $Region --output json | ConvertFrom-Json
        if ($desc.status -ne $last) {
            Write-Host ("    [{0:HH:mm:ss}] SFN={1}" -f (Get-Date), $desc.status) -ForegroundColor DarkGray
            $last = $desc.status
        }
        if ($terminal -contains $desc.status) { return $desc }
        Start-Sleep -Seconds 8
    }
    throw "SFN poll timed out after $TimeoutMinutes min (last status=$last)"
}

# =================================================================
# POSTGRES-STORAGE VERIFICATION (GET /documents/{doc_id})
# =================================================================
function Script:Confirm-Persisted([string]$DocId, [string]$TenantId, [System.Security.SecureString]$Secret) {
    $tok = Script:New-OperatorJwt -TenantId $TenantId -UserId "$TenantId-reader" -Role 'junior' -TtlMinutes 10 -Secret $Secret
    try {
        $r = Script:Invoke-LambdaDirect -Method 'GET' -Path "/documents/$DocId" -Bearer $tok
        if ($r.StatusCode -ne 200) {
            return [pscustomobject]@{ Persisted = $false; Status = "HTTP $($r.StatusCode)"; Body = $r.Body }
        }
        if ($r.Body.id -ne $DocId) {
            return [pscustomobject]@{ Persisted = $false; Status = "id mismatch"; Body = $r.Body }
        }
        return [pscustomobject]@{
            Persisted      = $true
            DocStatus      = $r.Body.status
            Kind           = $r.Body.kind
            SchemaVersion  = $r.Body.schema_version
            Body           = $r.Body
        }
    } finally {
        Remove-Variable tok -Force -ErrorAction SilentlyContinue
    }
}

# =================================================================
# EVIDENCE PACK FETCH
# =================================================================
function Script:Get-EvidencePack([string]$TenantId, [string]$DocId) {
    $prefix = "evidence/$TenantId/$DocId/"
    $ls = aws --no-cli-pager s3api list-objects-v2 `
        --bucket $script:IngestBucket --prefix $prefix `
        --region $Region --output json 2>&1 | ConvertFrom-Json
    if (-not $ls.Contents -or @($ls.Contents).Count -eq 0) {
        return $null
    }
    $packKey = (@($ls.Contents) | Where-Object { $_.Key -like "*export_evidence*" } | Select-Object -First 1).Key
    if (-not $packKey) { $packKey = @($ls.Contents)[0].Key }

    $packFile = New-TemporaryFile
    [void]$script:AllTmp.Add($packFile)
    try {
        aws --no-cli-pager s3api get-object `
            --bucket $script:IngestBucket --key $packKey `
            --region $Region $packFile.FullName | Out-Null
        if ($LASTEXITCODE -ne 0) { return $null }
        $text = Get-Content $packFile.FullName -Raw
        try { return $text | ConvertFrom-Json } catch { return $text }
    } finally {
        if (Test-Path $packFile.FullName) {
            Remove-Item $packFile.FullName -Force -ErrorAction SilentlyContinue
        }
    }
}

# =================================================================
# ACCURACY CHECK
# =================================================================
function Script:Compare-Extraction($Evidence, [string]$ExpectedPath) {
    if (-not (Test-Path $ExpectedPath)) {
        return [pscustomobject]@{ Measured = $false; Reason = "no expected sidecar"; Hits = @(); Misses = @() }
    }
    $expected = Get-Content $ExpectedPath -Raw | ConvertFrom-Json
    $fields   = $expected.fields
    $rules    = $expected.match_rules

    $flat = ($Evidence | ConvertTo-Json -Depth 20).ToLower()
    $hits   = @()
    $misses = @()
    foreach ($p in $fields.PSObject.Properties) {
        $name = $p.Name
        $want = ([string]$p.Value).ToLower()
        $rule = if ($rules -and $rules.PSObject.Properties[$name]) { $rules.$name } else { 'contains' }
        $matched = switch ($rule) {
            'equals'   { $flat -eq $want }
            'regex'    { $flat -match $want }
            'contains' { $flat.Contains($want) }
            default    { $flat.Contains($want) }
        }
        if ($matched) { $hits += $name } else { $misses += "$name (want: $($p.Value), rule: $rule)" }
    }
    return [pscustomobject]@{
        Measured = $true
        Hits     = $hits
        Misses   = $misses
        Rules    = $rules
    }
}

# =================================================================
# PER-DOCUMENT RUNNER
# =================================================================
function Script:Test-Document([string]$FilePath, [string]$TenantId, [System.Security.SecureString]$Secret, [hashtable]$ResumeLog) {
    $fmt = Script:Get-FormatSupport $FilePath
    if (-not $fmt.Supported) {
        return [pscustomobject]@{
            File = $FilePath; Sha256 = ""; Status = "UNSUPPORTED"
            DocId = $null; SfnStatus = $null; DocStatus = $null
            Accuracy = "n/a"; Message = $fmt.Reason
        }
    }

    $sha = (Get-FileHash $FilePath -Algorithm SHA256).Hash.ToLower()
    if ($Resume -and $ResumeLog.ContainsKey($sha) -and $ResumeLog[$sha].status -eq "PASS") {
        return [pscustomobject]@{
            File = $FilePath; Sha256 = $sha; Status = "SKIP"
            DocId = $ResumeLog[$sha].doc_id; SfnStatus = "cached-PASS"; DocStatus = "cached-PASS"
            Accuracy = "n/a"; Message = "resume: prior PASS"
        }
    }

    Write-Host "`n>> $([IO.Path]::GetFileName($FilePath))" -ForegroundColor Cyan
    Write-Host "   sha256 = $sha"

    try {
        $up = Script:Invoke-S3Upload -FilePath $FilePath -TenantId $TenantId
        Write-Host ("   upload : s3://{0}/{1}" -f $script:IngestBucket, $up.UploadKey)

        $exec = Script:Find-SfnExecution -SourceUri $up.SourceUri -UploadStartUtc $up.UploadStart
        if (-not $exec) {
            return [pscustomobject]@{
                File = $FilePath; Sha256 = $sha; Status = "FAIL"
                DocId = $null; SfnStatus = "not-started"; DocStatus = $null
                Accuracy = "n/a"; Message = "SFN never started within 2 min of upload"
            }
        }
        Write-Host "   sfn    = $($exec.ExecutionArn)"
        Write-Host "   docId  = $($exec.DocumentId)"

        $desc = Script:Wait-SfnTerminal -ExecutionArn $exec.ExecutionArn -TimeoutMinutes $PerDocTimeoutMinutes
        if ($desc.status -ne 'SUCCEEDED') {
            return [pscustomobject]@{
                File = $FilePath; Sha256 = $sha; Status = "FAIL"
                DocId = $exec.DocumentId; SfnStatus = $desc.status; DocStatus = $null
                Accuracy = "n/a"; Message = "SFN terminal=$($desc.status); cause=$($desc.cause)"
            }
        }

        $persist = Script:Confirm-Persisted -DocId $exec.DocumentId -TenantId $TenantId -Secret $Secret
        if (-not $persist.Persisted) {
            return [pscustomobject]@{
                File = $FilePath; Sha256 = $sha; Status = "FAIL"
                DocId = $exec.DocumentId; SfnStatus = "SUCCEEDED"; DocStatus = $persist.Status
                Accuracy = "n/a"; Message = "SFN SUCCEEDED but DB persist absent"
            }
        }
        Write-Host "   dbRow  = status=$($persist.DocStatus) kind=$($persist.Kind) schema=$($persist.SchemaVersion)"

        $pack = Script:Get-EvidencePack -TenantId $TenantId -DocId $exec.DocumentId
        $expectedPath = [IO.Path]::ChangeExtension($FilePath, ".expected.json")
        $accuracy = "n/a"
        $accMsg   = ""
        if ($pack) {
            Write-Host "   pack   = s3://$($script:IngestBucket)/evidence/$TenantId/$($exec.DocumentId)/..."
            if (Test-Path $expectedPath) {
                $cmp = Script:Compare-Extraction -Evidence $pack -ExpectedPath $expectedPath
                if ($cmp.Measured) {
                    $totalFields = @($cmp.Hits).Count + @($cmp.Misses).Count
                    $accuracy = "{0}/{1}" -f @($cmp.Hits).Count, $totalFields
                    if (@($cmp.Misses).Count -gt 0) {
                        $accMsg = "misses: " + ($cmp.Misses -join "; ")
                    }
                }
            } else {
                $accMsg = "(no sidecar .expected.json; accuracy not measured)"
            }
        } else {
            $accMsg = "evidence pack not found under evidence/$TenantId/$($exec.DocumentId)/"
        }

        $status = "PASS"
        if (-not $pack) { $status = "FAIL" }
        elseif ($accuracy -ne "n/a") {
            if ($accMsg -match '^misses:') { $status = "FAIL" }
        }

        return [pscustomobject]@{
            File = $FilePath; Sha256 = $sha; Status = $status
            DocId = $exec.DocumentId; SfnStatus = $desc.status; DocStatus = $persist.DocStatus
            Accuracy = $accuracy; Message = $accMsg
        }
    } catch {
        return [pscustomobject]@{
            File = $FilePath; Sha256 = $sha; Status = "FAIL"
            DocId = $null; SfnStatus = $null; DocStatus = $null
            Accuracy = "n/a"; Message = $_.Exception.Message
        }
    }
}

# =================================================================
# MAIN
# =================================================================
$script:AllTmp = New-Object System.Collections.ArrayList
$script:SecureJwt = $null
$script:PrevOutputEncoding = $OutputEncoding

try {
    Script:Invoke-Preflight

    if ($GenerateFixtures -or (-not $InputPath)) {
        Write-Host "`nGenerating synthetic fixtures under tests/fixtures/" -ForegroundColor Cyan
        Script:New-SyntheticFixtures
    }

    $inputs = @()
    if ($InputPath) {
        if (-not (Test-Path $InputPath)) { throw "-InputPath '$InputPath' does not exist" }
        $item = Get-Item $InputPath
        if ($item.PSIsContainer) {
            $inputs = @(Get-ChildItem -Path $InputPath -File | Sort-Object Name | ForEach-Object { $_.FullName })
        } else {
            $inputs = @($item.FullName)
        }
    } else {
        $inputs = @(
            (Resolve-Path "tests/fixtures/e2e_invoice_a.pdf").Path,
            (Resolve-Path "tests/fixtures/e2e_invoice_b.pdf").Path
        )
    }

    if (@($inputs).Count -eq 0) { throw "no input files resolved" }
    Write-Host "`nInputs ($(@($inputs).Count)):" -ForegroundColor Cyan
    foreach ($i in $inputs) { "  - $i" }

    $resumeLog = Script:Read-ResumeLog
    if ($Resume) { Write-Host "`nResume: skipping SHA-256s with prior PASS" -ForegroundColor Cyan }

    Write-Host "`nFetching JWT signing secret from Secrets Manager..." -ForegroundColor Cyan
    $script:SecureJwt = Script:Get-JwtSecureString
    "  secret: cached in SecureString (will be Dispose()d in finally)"

    Write-Host "`nVerifying tenant '$Tenant' (idempotent upsert)..." -ForegroundColor Cyan
    Script:Confirm-Tenant -TenantId $Tenant -Secret $script:SecureJwt

    $results = @()
    $idx = 0
    foreach ($f in $inputs) {
        $idx++
        Write-Host ("`n--- [{0}/{1}] ---" -f $idx, @($inputs).Count) -ForegroundColor Magenta
        $res = Script:Test-Document -FilePath $f -TenantId $Tenant -Secret $script:SecureJwt -ResumeLog $resumeLog
        $results += $res
        if ($res.Sha256) {
            $resumeLog[$res.Sha256] = @{
                status    = $res.Status
                doc_id    = $res.DocId
                timestamp = (Get-Date).ToUniversalTime().ToString("o")
                message   = $res.Message
            }
            Script:Save-ResumeLog -Log $resumeLog
        }
    }

    Write-Host ("`n{0}" -f ("=" * 72)) -ForegroundColor Cyan
    Write-Host "SUMMARY" -ForegroundColor Cyan
    Write-Host ("{0}" -f ("=" * 72)) -ForegroundColor Cyan
    $results | Format-Table @{N='File'; E={[IO.Path]::GetFileName($_.File)}; Width=35},
                            @{N='Status'; E={$_.Status}; Width=11},
                            @{N='SFN'; E={$_.SfnStatus}; Width=12},
                            @{N='DB'; E={$_.DocStatus}; Width=14},
                            @{N='Accuracy'; E={$_.Accuracy}; Width=10},
                            @{N='Message'; E={$_.Message}} -AutoSize -Wrap

    $pass = @($results | Where-Object { $_.Status -eq 'PASS' }).Count
    $fail = @($results | Where-Object { $_.Status -eq 'FAIL' }).Count
    $skip = @($results | Where-Object { $_.Status -eq 'SKIP' }).Count
    $un   = @($results | Where-Object { $_.Status -eq 'UNSUPPORTED' }).Count
    $color = if ($fail -eq 0) { 'Green' } else { 'Red' }
    Write-Host ("`npass={0}  fail={1}  skip={2}  unsupported={3}  total={4}" -f $pass, $fail, $skip, $un, @($results).Count) -ForegroundColor $color
    Write-Host ("elapsed: {0:N1} s" -f ((Get-Date) - $script:StartTime).TotalSeconds)

    if ($fail -gt 0) { exit 1 } else { exit 0 }
}
finally {
    if ($script:SecureJwt) {
        try { $script:SecureJwt.Dispose() } catch { }
        $script:SecureJwt = $null
    }
    foreach ($f in $script:AllTmp) {
        if ($f -and (Test-Path $f.FullName)) {
            Remove-Item $f.FullName -Force -ErrorAction SilentlyContinue
        }
    }
    if ($env:PRAJ_JWT_SECRET) { $env:PRAJ_JWT_SECRET = "" }
    $OutputEncoding = $script:PrevOutputEncoding
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
}
