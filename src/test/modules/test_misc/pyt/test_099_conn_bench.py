# Temporary benchmark: cost of a query, a new connection and a psql run.

import os
import statistics
import subprocess
import time

from pgpyt.paths import BINDIR


def bench(name, n, fn):
    ts = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t) * 1000)
    # Straight to fd 2: the pgtap plugin owns stdout, and meson --verbose
    # shows stderr.
    line = (
        f"# {name:40s} median {statistics.median(ts):8.3f} ms"
        f"   min {min(ts):8.3f} ms\n"
    )
    os.write(2, line.encode())


def test_conn_bench(pg, capsys):
    pg.sql("SELECT 1")

    def new_conn():
        with pg.connect() as c:
            c.sql("SELECT 1")

    psql = os.path.join(BINDIR, "psql")
    env = {**os.environ, **pg.connection_env()}

    def run_psql():
        subprocess.run(
            [psql, "-X", "-A", "-t", "-c", "SELECT 1"],
            check=True,
            capture_output=True,
            env=env,
        )

    with capsys.disabled():
        bench("python: query on cached conn", 500, lambda: pg.sql("SELECT 1"))
        bench("python: new connection + query", 200, new_conn)
        bench("python: poll_query_until, true at once", 200,
              lambda: pg.poll_query_until("SELECT true"))
        bench("python: subprocess psql -c", 100, run_psql)
