<#
.SYNOPSIS
    Compute a PostgreSQL SCRAM-SHA-256 password verifier from a plaintext.

.DESCRIPTION
    PostgreSQL accepts two forms in CREATE/ALTER ROLE ... PASSWORD <x>:
      (1) plaintext     -- Postgres hashes and stores. Plaintext traverses
                          the wire + lands in logs if log_statement=all.
      (2) pre-hashed    -- Postgres stores verbatim. Only the hash
                          (one-way, salted, 4096 PBKDF2 rounds) traverses
                          the wire and lands in logs.

    This helper computes form (2) client-side so the operator never sends
    plaintext over the wire to RDS. The output is the exact string to
    export into $env:PRAJ_APP_PW before invoking scripts/db/bootstrap-staging.sql.

    Format (PostgreSQL SCRAM verifier, RFC 5802/7677):
        SCRAM-SHA-256$<iterations>:<base64-salt>$<base64-StoredKey>:<base64-ServerKey>

    Derivation:
        SaltedPassword = PBKDF2-HMAC-SHA-256(password, salt, iterations, 32 bytes)
        ClientKey      = HMAC-SHA-256(SaltedPassword, "Client Key")
        StoredKey      = SHA-256(ClientKey)
        ServerKey      = HMAC-SHA-256(SaltedPassword, "Server Key")

.PARAMETER Password
    Plaintext password. Never leaves this process; the output is the
    SCRAM verifier string. Avoid passing via argv on multi-user machines
    (use -PasswordFromEnv to read from PRAJ_APP_PLAINTEXT instead).

.PARAMETER PasswordFromEnv
    Read the plaintext from the PRAJ_APP_PLAINTEXT environment variable
    instead of the -Password argument. Keeps the plaintext out of argv.

.PARAMETER Iterations
    PBKDF2 iteration count. RFC 7677 recommends >= 4096. Default 4096
    matches RDS PG 16's own behaviour when it hashes a plaintext.

.PARAMETER Salt
    Optional 16-byte salt (base64-encoded string). If omitted, a fresh
    cryptographically-random 16-byte salt is generated. Supply a salt
    only for deterministic self-test runs; production use should always
    rely on the default (random).

.EXAMPLE
    # Recommended operator flow:
    $buf = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buf)
    $env:PRAJ_APP_PLAINTEXT = [Convert]::ToBase64String($buf).TrimEnd('=').Replace('+','-').Replace('/','_')
    $env:PRAJ_APP_PW        = & scripts/db/compute-scram-password.ps1 -PasswordFromEnv
    # Store $env:PRAJ_APP_PLAINTEXT in Secrets Manager (runtime consumes it);
    # $env:PRAJ_APP_PW goes into bootstrap-staging.sql via \getenv.

.EXAMPLE
    # Deterministic self-test
    scripts/db/compute-scram-password.ps1 -Password 'pencil' -Salt 'W22ZaJ0SNY7soEsUEjb6gQ==' -Iterations 4096

.NOTES
    Requires .NET Framework 4.7.2+ (Rfc2898DeriveBytes w/ HashAlgorithmName).
    Compatible with Windows PowerShell 5.1 and PowerShell 7+.
    No external dependencies; uses System.Security.Cryptography only.
#>
[CmdletBinding(DefaultParameterSetName='FromEnv')]
param(
    # S1 (2026-11-30): -Password is retained ONLY for the RFC 7677
    # deterministic test vector. For any operator use it leaks the
    # plaintext via argv (Task Manager / Get-WmiObject Win32_Process)
    # AND via PSReadLine's ConsoleHost_history.txt on default Win10/11.
    # Operators MUST use -PasswordSecure or -PasswordFromEnv.
    [Parameter(Mandatory, ParameterSetName='Explicit')]
    [string] $Password,

    # S1 (2026-11-30): argv-safe + PSReadLine-safe interactive path.
    # Operator runs:  Read-Host -AsSecureString  OR  ConvertTo-SecureString
    # and passes the SecureString. Decoded briefly in managed memory
    # only; argv shows the SecureString placeholder, not the plaintext.
    [Parameter(Mandatory, ParameterSetName='Secure')]
    [System.Security.SecureString] $PasswordSecure,

    [Parameter(Mandatory, ParameterSetName='FromEnv')]
    [switch] $PasswordFromEnv,

    [Parameter(ParameterSetName='FromEnv')]
    [string] $EnvVarName = 'PRAJ_APP_PLAINTEXT',

    [int] $Iterations = 4096,

    [string] $Salt
)

$ErrorActionPreference = 'Stop'

# Resolve the plaintext without echoing it.
switch ($PSCmdlet.ParameterSetName) {
    'FromEnv' {
        $resolvedPassword = [Environment]::GetEnvironmentVariable($EnvVarName)
        if ([string]::IsNullOrEmpty($resolvedPassword)) {
            throw "compute-scram-password: environment variable $EnvVarName is unset or empty."
        }
    }
    'Secure' {
        # Idiomatic SecureString → managed string decode. Uses the same
        # Marshal.SecureStringToBSTR path under the hood but with
        # automatic cleanup of the unmanaged buffer.
        $cred = New-Object System.Net.NetworkCredential('', $PasswordSecure)
        try {
            $resolvedPassword = $cred.Password
        } finally {
            # NetworkCredential does not expose a scrub, but dropping
            # the reference and inviting a GC is the best .NET offers
            # without unsafe code; the managed string itself is interned.
            $cred = $null
        }
    }
    'Explicit' {
        Write-Warning ("compute-scram-password: -Password puts plaintext in argv " +
                       "(visible to Get-WmiObject Win32_Process) AND in " +
                       "ConsoleHost_history.txt on default Win10/11 PSReadLine. " +
                       "Use -PasswordSecure or -PasswordFromEnv for operator use; " +
                       "-Password is retained only for the RFC 7677 self-test vector. " +
                       "If you must proceed interactively with -Password, first run: " +
                       "Set-PSReadLineOption -HistorySaveStyle SaveNothing")
        $resolvedPassword = $Password
    }
    default {
        throw "compute-scram-password: no parameter set matched (should not happen)"
    }
}

if ($Iterations -lt 4096) {
    throw "compute-scram-password: iterations must be >= 4096 per RFC 7677 (got $Iterations)."
}

# Resolve / generate the salt.
if ([string]::IsNullOrEmpty($Salt)) {
    $saltBytes = New-Object byte[] 16
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($saltBytes) } finally { $rng.Dispose() }
} else {
    try {
        $saltBytes = [Convert]::FromBase64String($Salt)
    } catch {
        throw "compute-scram-password: -Salt must be base64. Got: $Salt"
    }
    if ($saltBytes.Length -ne 16) {
        throw "compute-scram-password: -Salt must decode to exactly 16 bytes (got $($saltBytes.Length))."
    }
}

# PBKDF2-HMAC-SHA-256 -> SaltedPassword (32 bytes).
$pwBytes = [System.Text.Encoding]::UTF8.GetBytes($resolvedPassword)
$pbkdf2 = New-Object System.Security.Cryptography.Rfc2898DeriveBytes(
    $pwBytes, $saltBytes, $Iterations,
    [System.Security.Cryptography.HashAlgorithmName]::SHA256
)
try {
    $saltedPw = $pbkdf2.GetBytes(32)
} finally {
    $pbkdf2.Dispose()
}

# ClientKey = HMAC-SHA-256(SaltedPassword, "Client Key")
# StoredKey = SHA-256(ClientKey)
# ServerKey = HMAC-SHA-256(SaltedPassword, "Server Key")
$hmacA = New-Object System.Security.Cryptography.HMACSHA256(,$saltedPw)
try {
    $clientKey = $hmacA.ComputeHash([System.Text.Encoding]::ASCII.GetBytes('Client Key'))
} finally { $hmacA.Dispose() }

$sha = [System.Security.Cryptography.SHA256]::Create()
try {
    $storedKey = $sha.ComputeHash($clientKey)
} finally { $sha.Dispose() }

$hmacB = New-Object System.Security.Cryptography.HMACSHA256(,$saltedPw)
try {
    $serverKey = $hmacB.ComputeHash([System.Text.Encoding]::ASCII.GetBytes('Server Key'))
} finally { $hmacB.Dispose() }

# Format: SCRAM-SHA-256$<iter>:<b64-salt>$<b64-storedkey>:<b64-serverkey>
$saltB64      = [Convert]::ToBase64String($saltBytes)
$storedKeyB64 = [Convert]::ToBase64String($storedKey)
$serverKeyB64 = [Convert]::ToBase64String($serverKey)

$verifier = 'SCRAM-SHA-256$' + $Iterations.ToString() + ':' + $saltB64 +
            '$' + $storedKeyB64 + ':' + $serverKeyB64

# Best-effort scrub of plaintext material from managed memory.
for ($i = 0; $i -lt $pwBytes.Length; $i++)   { $pwBytes[$i]   = 0 }
for ($i = 0; $i -lt $saltedPw.Length; $i++)  { $saltedPw[$i]  = 0 }
for ($i = 0; $i -lt $clientKey.Length; $i++) { $clientKey[$i] = 0 }

Write-Output $verifier
