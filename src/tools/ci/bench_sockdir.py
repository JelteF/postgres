"""Microbenchmark: what does making the socket directory cost on Windows?

Compares, per directory created and removed again:
- mkdtemp: tempfile.mkdtemp(), which since the CVE-2024-4030 fix gives the
  directory an owner-only ACL (the postmaster can't use it)
- mkdir: a plain os.mkdir() with a random name (the current fix)
- mkdtemp+icacls: mkdtemp() plus an icacls /grant for the current user
"""

import os
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

N = 100
USER = f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}"


def mkdtemp():
    return tempfile.mkdtemp(prefix="pytest_postgres_sock")


def plain_mkdir():
    d = os.path.join(tempfile.gettempdir(), "pytest_postgres_sock" + secrets.token_hex(8))
    os.mkdir(d)
    return d


def mkdtemp_icacls():
    d = tempfile.mkdtemp(prefix="pytest_postgres_sock")
    subprocess.run(["icacls", d, "/grant", f"{USER}:(OI)(CI)F", "/q"],
                   check=True, stdout=subprocess.DEVNULL)
    return d


def show_acl(name, make):
    d = make()
    out = subprocess.run(["icacls", d], capture_output=True, text=True).stdout
    print(f"--- ACL with {name}:\n{out.strip()}\n", flush=True)
    shutil.rmtree(d)


print(f"python {sys.version} on {sys.platform}, user {USER}\n")
variants = [("mkdtemp", mkdtemp), ("mkdir", plain_mkdir), ("mkdtemp+icacls", mkdtemp_icacls)]
for name, make in variants:
    show_acl(name, make)

times = {name: [] for name, _ in variants}
# Interleaved, so that a briefly slow machine affects all variants alike.
for _ in range(N):
    for name, make in variants:
        t0 = time.perf_counter()
        d = make()
        shutil.rmtree(d)
        times[name].append(time.perf_counter() - t0)

print(f"{'variant':<16} {'min':>9} {'median':>9} {'mean':>9} {'max':>9}  (ms, n={N})")
for name, ts in times.items():
    ms = [t * 1000 for t in ts]
    print(f"{name:<16} {min(ms):9.2f} {statistics.median(ms):9.2f} "
          f"{statistics.mean(ms):9.2f} {max(ms):9.2f}")
