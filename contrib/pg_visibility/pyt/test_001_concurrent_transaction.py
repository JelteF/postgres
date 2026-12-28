# Copyright (c) 2021-2026, PostgreSQL Global Development Group

"""Port of contrib/pg_visibility/t/001_concurrent_transaction.pl.

Checks that a concurrent transaction doesn't cause false negatives in the
pg_check_visible() function, on both a primary and a streaming standby. Also
checks that a standby can restart after replaying a VM clear followed by a VM
truncation.
"""

import re


def test_concurrent_transaction(create_pg):
    primary = create_pg(
        "pgvis_main",
        allows_streaming=True,
        conf={"autovacuum": False, "checkpoint_timeout": "1h"},
    )

    backup = primary.backup("my_backup")
    standby = create_pg("pgvis_standby", from_backup=backup, streaming_primary=primary)

    # A background session holding an open transaction, so its snapshot stays
    # alive while the table below is vacuumed.
    primary.sql("CREATE DATABASE other_database")
    bsession = primary.connect(dbname="other_database")
    bsession.sql_batch("BEGIN", "SELECT txid_current()")

    primary.sql("CREATE EXTENSION pg_visibility")
    primary.sql("CREATE TABLE vacuum_test AS SELECT 42 i")
    primary.sql("VACUUM (disable_page_skipping) vacuum_test")

    # No false negatives on the primary.
    assert primary.sql("SELECT * FROM pg_check_visible('vacuum_test')") == []

    # ... nor on the standby once it has replayed the changes.
    primary.wait_for_catchup(standby)
    assert standby.sql("SELECT * FROM pg_check_visible('vacuum_test')") == []

    bsession.sql("COMMIT")
    bsession.close()

    # A WAL record clearing a VM bit registers the VM block. Make sure a
    # standby that crashes after the VM fork was truncated, and so replays the
    # clear again against a missing VM block, doesn't leave an unresolved
    # invalid-page reference behind: the VM truncation record must forget it.
    primary.sql_batch(
        "CREATE TABLE vm_truncate_test AS SELECT generate_series(1, 500) i",
        "VACUUM (FREEZE) vm_truncate_test",
    )

    # Move the standby's restart point past the VM set but before the VM clear.
    primary.sql("CHECKPOINT")
    primary.wait_for_catchup(standby)
    standby.sql("CHECKPOINT")

    # Without full page images, the VM clear is replayed as a plain delta.
    primary.append_conf(full_page_writes=False)
    primary.reload()
    primary.poll_query_until("SELECT current_setting('full_page_writes') = 'off'")

    primary.sql_batch(
        "UPDATE vm_truncate_test SET i = 0 WHERE i = 1",
        "SELECT pg_truncate_visibility_map('vm_truncate_test')",
    )
    primary.wait_for_catchup(standby)

    assert standby.sql("SELECT pg_relation_size('vm_truncate_test', 'vm')") == 0

    # Crash the standby; redo restarts before the VM clear.
    standby.stop("immediate")
    log_offset = standby.current_log_position()
    standby.start()
    assert not re.search(
        r"WAL contains references to invalid pages", standby.log_since(log_offset)
    )
