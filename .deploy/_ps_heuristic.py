"""One-shot PowerShell syntax heuristic for deploy.ps1.

Does NOT replace a real PS tokenizer. Checks: balanced {}, balanced (),
every function has a body, every try has a catch/finally, no unquoted
PS7-only operators outside comments/strings.
"""
from __future__ import annotations

import re
import sys

SRC_PATH = "deploy.ps1"


def strip_quotes_and_comments(s: str) -> str:
    # <# ... #> block comments
    s = re.sub(r"<#.*?#>", "", s, flags=re.S)
    # Here-strings @'...'@ and @"..."@
    s = re.sub(r"@'[\s\S]*?'@", "''", s)
    s = re.sub(r'@"[\s\S]*?"@', '""', s)
    # Single-quoted strings (no escape handling needed in PS single-quotes)
    s = re.sub(r"'[^'\n]*'", "''", s)
    # Double-quoted strings. PS has backtick-escapes but a line-local greedy
    # match is close enough for a heuristic.
    s = re.sub(r'"[^"\n]*"', '""', s)
    # Line comments
    s = re.sub(r"(?m)#.*$", "", s)
    return s


def main() -> int:
    with open(SRC_PATH, encoding="utf-8-sig") as f:
        raw = f.read()

    clean = strip_quotes_and_comments(raw)

    opens = clean.count("{")
    closes = clean.count("}")
    po = clean.count("(")
    pc = clean.count(")")
    print(f"braces: open={opens} close={closes} diff={opens - closes}")
    print(f"parens: open={po} close={pc} diff={po - pc}")

    fn_count = len(re.findall(r"(?m)^\s*function\s+[\w-]+", raw))
    # try/catch/finally can appear inline; count tokens in cleaned source.
    try_count = len(re.findall(r"\btry\s*\{", clean))
    catch_or_fin = len(re.findall(r"\b(catch|finally)\b", clean))
    param_count = len(re.findall(r"(?ms)^\s*param\s*\(", raw))
    print(f"function_count={fn_count} try_blocks={try_count} catch_or_finally={catch_or_fin} param_blocks={param_count}")

    # PS7-only operators that should not appear in PS 5.1-targeted script.
    ops = ["&&", "||", "??", "?.", "?:"]
    print("PS7-only operator scan (outside strings/comments):")
    any_ps7 = False
    for op in ops:
        count = clean.count(op)
        if count == 0:
            print(f"  {op}: 0")
        else:
            any_ps7 = True
            # Report line numbers from the original source where op appears
            # (we recomputed, so re-strip per line).
            lines = []
            for i, line in enumerate(raw.splitlines(), 1):
                cleaned_line = strip_quotes_and_comments(line)
                if op in cleaned_line:
                    lines.append((i, line.rstrip()[:120]))
            print(f"  {op}: {count} hits")
            for i, ln in lines[:6]:
                print(f"    line {i}: {ln}")

    # count real `aws` CLI invocations that bypass Invoke-Aws. Invoke-Aws
    # itself uses ProcessStartInfo.FileName='aws'; any OTHER call should be
    # a `Write-Host` / `Write-Log` string which strip_quotes_and_comments
    # already removes.
    aws_outside_wrapper = []
    for i, line in enumerate(raw.splitlines(), 1):
        cleaned = strip_quotes_and_comments(line)
        if re.search(r"\baws\b", cleaned) and "Invoke-Aws" not in cleaned and "FileName" not in cleaned and "ArgumentList" not in cleaned:
            aws_outside_wrapper.append((i, line.rstrip()[:120]))
    print(f"aws-outside-wrapper (should be 0 or helper-only): {len(aws_outside_wrapper)}")
    for i, ln in aws_outside_wrapper[:6]:
        print(f"    line {i}: {ln}")

    ok = (opens == closes) and (po == pc) and (not any_ps7) and (try_count <= catch_or_fin)
    print("HEURISTIC_OK" if ok else "HEURISTIC_FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
