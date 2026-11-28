"""Dockerfile arm64 and requirements compatibility check."""
from __future__ import annotations

import re

with open("docker/Dockerfile") as f:
    src = f.read()

m = re.search(r"FROM\s+(\S+)\s+AS lambda", src)
print("lambda FROM =", m.group(1) if m else "MISSING")
print("has public.ecr base =", "public.ecr" in src)

print("amd64 pins:", re.findall(r"--platform=linux/amd64|x86_64", src))
print("apt psycopg2:", re.findall(r"apt-get install[^\n]*psycopg2", src))

with open("requirements.txt") as f:
    req = f.read()

suspect_pkgs = ["psycopg2-binary", "psycopg2", "python-ldap", "cryptography", "lxml", "pycurl"]
present = []
for pkg in suspect_pkgs:
    if re.search(rf"(?m)^{re.escape(pkg)}\b", req):
        present.append(pkg)
print("arm64-concern pkgs present:", present)
print("psycopg mentions:", re.findall(r"(?m)^(psycopg\S*)", req))
