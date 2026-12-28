# Copyright (c) 2026, PostgreSQL Global Development Group

"""Port of src/test/modules/test_autovacuum/t/001_parallel_autovacuum.pl.

Tests parallel autovacuum: that a table with enough indexes and the right
reloptions is vacuumed in parallel, that the leader propagates cost-based
delay parameters (including a cost limit rebalance) to the parallel workers,
and that the parallel workers can be terminated by DROP DATABASE FORCE and by
a role with privileges of pg_signal_autovacuum_worker.
"""

import re

import pgpyt

POINT = "autovacuum-start-parallel-vacuum"
TERMINATED = (
    r'FATAL: .*terminating background worker "parallel worker" '
    r"due to administrator command"
)


@pgpyt.require_injection_points()
def test_parallel_autovacuum(create_pg):
    # One autovacuum worker, autovacuum logging only on the test table, so the
    # log checks below match only the expected activity.
    #
    # Autovacuum must trigger for nothing but the tables the test re-enables
    # via reloptions. A worker spawned by catalog churn would skew the cost
    # balance, and an injection point attached below would trap it, eating
    # the only free worker slot.
    node = create_pg(
        "autovac",
        conf={
            "autovacuum_max_workers": 1,
            "autovacuum_worker_slots": 2,
            "autovacuum_max_parallel_workers": 2,
            "max_worker_processes": 10,
            "max_parallel_workers": 10,
            "log_min_messages": "debug2",
            "autovacuum_naptime": "1s",
            "min_parallel_index_scan_size": 0,
            "log_autovacuum_min_duration": -1,
            "autovacuum_vacuum_threshold": 100000,
            "autovacuum_analyze_threshold": 100000,
            "autovacuum_vacuum_insert_threshold": -1,
        },
        auth_roles=["regress_dbowner"],
    )
    node.sql("CREATE EXTENSION injection_points")

    node.sql(
        "CREATE TABLE test_autovac ("
        "  id SERIAL PRIMARY KEY,"
        "  col_1 INTEGER, col_2 INTEGER, col_3 INTEGER, col_4 INTEGER"
        ") WITH (autovacuum_parallel_workers = 2, log_autovacuum_min_duration = 0,"
        "  autovacuum_vacuum_threshold = 50)"
    )
    node.sql(
        "INSERT INTO test_autovac SELECT g, g + 1, g + 2, g + 3 "
        "FROM generate_series(1, 10000) AS g"
    )
    for i in (1, 2, 3):
        node.sql(f"CREATE INDEX idx_col_{i} ON test_autovac (col_{i})")

    def prepare(test_number):
        # Disable autovacuum on the table and generate dead tuples. Use a
        # one-shot connection: pgstat_report_stat() forces a flush on backend
        # exit, whereas on the shared cached connection this update's dead
        # tuple count could sit unflushed for up to PGSTAT_IDLE_INTERVAL,
        # stalling autovacuum from picking it up in time.
        node.sql_oneshot("ALTER TABLE test_autovac SET (autovacuum_enabled = false)")
        node.sql_oneshot(f"UPDATE test_autovac SET col_1 = {test_number}")

    # Test 1: the table can be autovacuumed in parallel.
    prepare(1)
    offset = node.current_log_position()
    node.sql("ALTER TABLE test_autovac SET (autovacuum_enabled = true)")
    node.wait_for_log(
        r"parallel workers: index vacuum: 2 planned, 2 launched in total", offset
    )

    # Test 2: the leader propagates cost-based parameters to parallel workers.
    prepare(2)
    offset = node.current_log_position()
    node.sql(f"SELECT injection_points_attach('{POINT}', 'wait')")
    node.sql(
        "ALTER TABLE test_autovac "
        "SET (autovacuum_parallel_workers = 1, autovacuum_enabled = true)"
    )
    # Wait until the parallel autovacuum is initialized.
    node.wait_for_event("autovacuum worker", POINT)

    # Update the shared cost-based delay parameters. These ALTER SYSTEM
    # statements and the reload all run on one server with no bounce, and the
    # new values are consumed by the autovacuum worker rather than this session.
    node.sql("ALTER SYSTEM SET autovacuum_vacuum_cost_limit = 500")
    node.sql("ALTER SYSTEM SET autovacuum_vacuum_cost_delay = 5")
    node.sql("ALTER SYSTEM SET vacuum_cost_page_miss = 10")
    node.sql("ALTER SYSTEM SET vacuum_cost_page_dirty = 10")
    node.sql("ALTER SYSTEM SET vacuum_cost_page_hit = 10")
    node.sql("ALTER SYSTEM SET track_cost_delay_timing = true")
    node.sql("SELECT pg_reload_conf()")

    # Resume the leader; it updates the shared params during heap scan and
    # launches a worker, which picks them up while processing indexes.
    node.sql(f"SELECT injection_points_wakeup('{POINT}')")
    node.wait_for_log(
        r"parallel autovacuum worker updated cost params: cost_limit=500, "
        r"cost_delay=5, cost_page_miss=10, cost_page_dirty=10, cost_page_hit=10, "
        r"track_cost_delay_timing=yes",
        offset,
    )

    node.sql(f"SELECT injection_points_detach('{POINT}')")

    # Test 3: a cost limit rebalance reaches the parallel workers. The leader
    # pauses right after taking the shared cost param snapshot (balance = 1,
    # limit 500), then a second autovacuum worker joins the balance
    # (balance = 2, limit 250) and is held there for the rest of the test.
    # After resume, the parallel workers' first parameter load must show the
    # rebalanced 250, not the snapshotted 500.
    #
    # The second worker's table lives in another database: no cost
    # reloptions, so it participates in balancing.
    node.sql("CREATE DATABASE regress_db2")
    node.sql_batch_oneshot(
        "CREATE TABLE filler (id int) "
        "WITH (autovacuum_enabled = false, autovacuum_vacuum_threshold = 50)",
        "INSERT INTO filler SELECT g FROM generate_series(1, 1000) g",
        dbname="regress_db2",
    )

    node.sql("ALTER SYSTEM SET autovacuum_max_workers = 2")
    node.sql("SELECT pg_reload_conf()")

    prepare(3)
    node.sql_oneshot("UPDATE filler SET id = id + 1", dbname="regress_db2")

    db2oid = node.sql("SELECT oid FROM pg_database WHERE datname = 'regress_db2'")
    filleroid = node.sql_oneshot(
        "SELECT 'filler'::regclass::oid", dbname="regress_db2"
    )

    offset = node.current_log_position()

    # Pause the leader after the shared cost param snapshot. The leader is
    # past the hold point below by then, so that one only catches the second
    # worker.
    node.sql(f"SELECT injection_points_attach('{POINT}', 'wait')")
    node.sql("ALTER TABLE test_autovac SET (autovacuum_enabled = true)")
    node.wait_for_event("autovacuum worker", POINT)

    # Second worker -> balance = 2. Hold it there: if it were allowed to
    # finish, the balance would drop back to 1 before the leader resumes.
    node.sql(
        "SELECT injection_points_attach('autovacuum-worker-cost-balanced', 'wait')"
    )
    node.sql_oneshot(
        "ALTER TABLE filler SET (autovacuum_enabled = true)", dbname="regress_db2"
    )
    node.wait_for_log(
        rf"VacuumUpdateCosts\(db={db2oid}, rel={filleroid}, dobalance=yes, "
        r"cost_limit=250,",
        offset,
    )

    node.sql(f"SELECT injection_points_wakeup('{POINT}')")
    node.sql(f"SELECT injection_points_detach('{POINT}')")

    # The first param load must show the rebalanced limit.
    pattern = r"parallel autovacuum worker updated cost params: cost_limit=(\d+),"
    node.wait_for_log(pattern, offset)
    limits = re.findall(pattern, node.log_since(offset))
    assert limits[0] == "250", (
        f"parallel workers see the rebalanced cost limit, got sequence {limits}"
    )

    # Release the second worker.
    node.sql("SELECT injection_points_wakeup('autovacuum-worker-cost-balanced')")
    node.sql("SELECT injection_points_detach('autovacuum-worker-cost-balanced')")

    # Test 4: DROP DATABASE FORCE run by a non-superuser terminates both an
    # autovacuum worker and its parallel workers.
    node.sql_batch(
        "DROP TABLE test_autovac",
        "CREATE ROLE regress_dbowner LOGIN IN ROLE pg_signal_backend",
        "ALTER DATABASE regress_db2 OWNER TO regress_dbowner",
        "SELECT injection_points_attach('parallel-vacuum-worker-start', 'wait')",
    )
    node.sql_batch_oneshot(
        "CREATE TABLE tbl_fddb (a int, b int) "
        "WITH (autovacuum_parallel_workers = 1, autovacuum_vacuum_threshold = 1)",
        "INSERT INTO tbl_fddb SELECT g, g FROM generate_series(1, 100) g",
        "CREATE INDEX tbl_fddb_a ON tbl_fddb (a)",
        "CREATE INDEX tbl_fddb_b ON tbl_fddb (b)",
        "DELETE FROM tbl_fddb",
        dbname="regress_db2",
    )
    node.wait_for_event("parallel worker", "parallel-vacuum-worker-start")

    with node.log_contains(TERMINATED):
        node.sql_oneshot(
            "DROP DATABASE regress_db2 WITH (FORCE)", user="regress_dbowner"
        )

    # No wakeup, the held worker is already gone.
    node.sql("SELECT injection_points_detach('parallel-vacuum-worker-start')")

    # Test 5: a role with privileges of pg_signal_autovacuum_worker can
    # terminate a parallel worker launched by an autovacuum worker. One-shot,
    # so the DELETE's dead tuples are flushed to the stats on exit (see
    # prepare()).
    node.sql_batch_oneshot(
        "CREATE ROLE regress_signal_av IN ROLE pg_signal_autovacuum_worker",
        "SELECT injection_points_attach('parallel-vacuum-worker-start', 'wait')",
        "CREATE TABLE tbl_signal (a int, b int) "
        "WITH (autovacuum_parallel_workers = 1, autovacuum_vacuum_threshold = 1)",
        "INSERT INTO tbl_signal SELECT g, g FROM generate_series(1, 100) g",
        "CREATE INDEX tbl_signal_a ON tbl_signal (a)",
        "CREATE INDEX tbl_signal_b ON tbl_signal (b)",
        "DELETE FROM tbl_signal",
    )
    node.wait_for_event("parallel worker", "parallel-vacuum-worker-start")

    worker_pid = node.sql(
        "SELECT pid FROM pg_stat_activity "
        "WHERE backend_type = 'parallel worker' "
        "AND wait_event = 'parallel-vacuum-worker-start'"
    )

    # Detach the injection point so that it doesn't hold the parallel worker
    # again when autovacuum retries the table. The held worker keeps waiting.
    node.sql("SELECT injection_points_detach('parallel-vacuum-worker-start')")

    offset = node.current_log_position()
    result = node.sql_batch_oneshot(
        "SET ROLE regress_signal_av", f"SELECT pg_terminate_backend({worker_pid})"
    )
    assert result[-1] is True, (
        "pg_signal_autovacuum_worker can terminate parallel autovacuum workers"
    )
    node.wait_for_log(TERMINATED, offset)

    node.stop()
