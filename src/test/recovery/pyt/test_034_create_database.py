# Copyright (c) 2023-2026, PostgreSQL Global Development Group

"""Port of src/test/recovery/t/034_create_database.pl.

Tests WAL replay for CREATE DATABASE ... STRATEGY WAL_LOG: DDL run on the
template database after the new database is created (which modifies pg_class)
must persist a crash, since WAL_LOG copies the template's pg_class directly.
Also checks that a copied table's visibility map is replayed identically on a
standby.
"""


def test_create_database(create_pg):
    # Keep the template's pg_class pages in shared buffers between CREATE
    # DATABASE and CREATE TABLE. If CREATE TABLE reloads them after eviction,
    # the checkpoint can flush its changes even if CREATE DATABASE failed to
    # mark them permanent.
    node = create_pg("node", allows_streaming=True, conf={"shared_buffers": "16MB"})

    backup = node.backup("backup")
    standby = create_pg("standby", from_backup=backup, streaming_primary=node)

    db_template = "template1"
    db_new = "test_db_1"

    node.sql(f"CREATE DATABASE {db_new} STRATEGY WAL_LOG TEMPLATE {db_template}")

    # This table should persist on the template database.
    node.sql_oneshot("CREATE TABLE tab_db_after_create_1 (a INT)", dbname=db_template)

    # Flush the changes, then crash and replay them.
    node.sql("CHECKPOINT")
    node.stop("immediate")
    node.start()

    assert (
        node.sql_oneshot(
            "SELECT count(*) FROM pg_class WHERE relname LIKE 'tab_db_%'",
            dbname=db_template,
        )
        == 1
    ), "table exists on template after crash, with checkpoint"

    # The new database should have no tables from the template.
    assert (
        node.sql_oneshot(
            "SELECT count(*) FROM pg_class WHERE relname LIKE 'tab_db_%'",
            dbname=db_new,
        )
        == 0
    ), "no tables from template on new database after crash"

    # Copy a table with a populated visibility map into a second database.
    node.sql_batch_oneshot(
        """CREATE TABLE tab_db_before_create_2 AS
            SELECT generate_series(1, 10000) AS a""",
        "VACUUM (FREEZE) tab_db_before_create_2",
        dbname=db_template,
    )
    db_vm = "test_db_2"
    node.sql(f"CREATE DATABASE {db_vm} STRATEGY WAL_LOG TEMPLATE {db_template}")
    node.sql_oneshot("CREATE EXTENSION pg_visibility", dbname=db_vm)

    node.wait_for_catchup(standby)

    visibility_map_query = """
        SELECT blkno, all_visible, all_frozen
        FROM pg_visibility_map('tab_db_before_create_2')
        ORDER BY blkno
    """
    primary_visibility_map = node.sql_oneshot(
        visibility_map_query, simplify_result=False, dbname=db_vm
    )
    standby_visibility_map = standby.sql_oneshot(
        visibility_map_query, simplify_result=False, dbname=db_vm
    )
    assert node.sql_oneshot(
        "SELECT bool_or(all_frozen) FROM pg_visibility_map('tab_db_before_create_2')",
        dbname=db_vm,
    ), "copied table has an all-frozen page"
    assert standby_visibility_map == primary_visibility_map, (
        "copied table visibility map matches standby"
    )
