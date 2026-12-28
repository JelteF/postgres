# Copyright (c) 2025-2026, PostgreSQL Global Development Group

"""Port of src/test/modules/test_custom_stats/t/001_custom_stats.pl.

Tests custom pgstats (both variable- and fixed-sized): creation, updates and
reporting, persistence across a clean restart, loss after crash recovery,
resets for fixed-sized stats, and custom hash tables for variable-sized stats.
"""


def test_custom_stats(create_pg):
    node = create_pg(
        "custom_stats",
        conf={
            "shared_preload_libraries": "test_custom_var_stats, test_custom_fixed_stats"
        },
    )

    node.sql("CREATE EXTENSION test_custom_var_stats")
    node.sql("CREATE EXTENSION test_custom_fixed_stats")

    # Verify custom stats kinds appear in pg_stat_kind_info.
    assert node.sql(
        "SELECT id, name, builtin, fixed_amount, accessed_across_databases,"
        " write_to_file, own_hash FROM pg_stat_kind_info"
        " WHERE name LIKE 'test_custom%' ORDER BY id"
    ) == [
        (25, "test_custom_var_stats", False, False, True, True, False),
        (26, "test_custom_fixed_stats", False, True, False, True, False),
    ], "custom stats kinds visible in pg_stat_kind_info"

    def var_report(entry):
        return node.sql(f"SELECT * FROM test_custom_stats_var_report('{entry}')")

    def rel_tup_ins(relname):
        return node.sql(
            "SELECT n_tup_ins FROM pg_stat_user_tables WHERE relname = $1", relname
        )

    # Test variable-sized stats both in the shared dshash and in a dedicated
    # one. Statements that change stats run in their own session, so that no
    # backend keeps references to the entries around.
    for kind_name, own_hash in (
        ("test_custom_var_stats_own_hash", True),
        ("test_custom_var_stats", False),
    ):
        node.adjust_conf(**{"test_custom_var_stats.kind": kind_name})
        node.restart()

        assert (
            node.sql(
                "SELECT own_hash FROM pg_stat_kind_info WHERE name = $1", kind_name
            )
            == own_hash
        ), f"dedicated hash reported for {kind_name}"

        for i in range(1, 5):
            node.sql_oneshot(
                f"SELECT test_custom_stats_var_create('entry{i}', 'Test entry {i}')"
            )

        # Update counters: entry1=2, entry2=3, entry3=2, entry4=3
        node.sql_batch_oneshot(
            "SELECT test_custom_stats_var_update(name)"
            " FROM (VALUES ('entry1', 2), ('entry2', 3),"
            "              ('entry3', 2), ('entry4', 3)) AS stats(name, n),"
            "      generate_series(1, n)",
            "SELECT pg_stat_force_next_flush()",
        )

        assert var_report("entry1") == ("entry1", 2, "Test entry 1")
        assert var_report("entry2") == ("entry2", 3, "Test entry 2")
        assert var_report("entry3") == ("entry3", 2, "Test entry 3")
        assert var_report("entry4") == ("entry4", 3, "Test entry 4")

        # Drop via pgstat_drop_entry().
        node.sql_oneshot("SELECT * FROM test_custom_stats_var_drop('entry3')")
        assert var_report("entry3") == []

        # In the shared hash case, keep a relation stats entry of a different
        # kind around to exercise filtering by kind before the callback is
        # called.
        if not own_hash:
            node.sql_batch_oneshot(
                "CREATE TABLE test_custom_stats_shared_hash_rel(a int)",
                "INSERT INTO test_custom_stats_shared_hash_rel VALUES (1)",
                "SELECT pg_stat_force_next_flush()",
            )
            assert rel_tup_ins("test_custom_stats_shared_hash_rel") == 1

        # Drop via pgstat_drop_matching_entries().
        node.sql_oneshot("SELECT * FROM test_custom_stats_var_drop_matching('entry4')")
        assert var_report("entry4") == []
        if not own_hash:
            assert rel_tup_ins("test_custom_stats_shared_hash_rel") == 1, (
                "relation stats entry remains after custom stats drop"
            )

        # Persistence across a clean restart.
        node.stop()
        node.start()
        assert var_report("entry1") == ("entry1", 2, "Test entry 1")
        assert var_report("entry2") == ("entry2", 3, "Test entry 2")

        node.sql_oneshot("SELECT test_custom_stats_var_reset()")
        assert var_report("entry1") == ("entry1", 0, "Test entry 1")
        assert var_report("entry2") == ("entry2", 0, "Test entry 2")

        # Loss after crash recovery.
        node.stop("immediate")
        node.start()
        assert var_report("entry1") == []
        assert var_report("entry2") == []

        # Drop all variable-sized stats. The entry is created in the same
        # session as the drop so that it is freed immediately. The relation
        # stats are flushed before the drop so that they are visible to the
        # check done after it.
        node.sql_batch_oneshot(
            "CREATE TABLE IF NOT EXISTS test_drop_all (a int)",
            "INSERT INTO test_drop_all VALUES (1)",
            "SELECT pg_stat_force_next_flush()",
        )
        node.sql_batch_oneshot(
            "SELECT test_custom_stats_var_create('entry5', 'Test entry 5')",
            "SELECT test_custom_stats_var_drop_all()",
        )
        assert (
            node.sql(
                "SELECT entry_count FROM pg_stat_kind_info WHERE name = $1",
                kind_name,
            )
            == 0
        ), f"no entries after drop for {kind_name}"
        assert rel_tup_ins("test_drop_all") == 1, (
            f"relation stats remain after drop for {kind_name}"
        )

    def fixed_numcalls(only_reset=False):
        where = " WHERE stats_reset IS NOT NULL" if only_reset else ""
        return node.sql(f"SELECT numcalls FROM test_custom_stats_fixed_report(){where}")

    for _ in range(3):
        node.sql_oneshot("SELECT test_custom_stats_fixed_update()")
    assert fixed_numcalls() == 3

    # Persistence across a clean restart.
    node.stop()
    node.start()
    assert fixed_numcalls() == 3

    # Crash recovery resets fixed-sized stats, setting the reset timestamp.
    node.stop("immediate")
    node.start()
    assert fixed_numcalls(only_reset=True) == 0

    # Manual reset.
    for _ in range(3):
        node.sql_oneshot("SELECT test_custom_stats_fixed_update()")
    assert fixed_numcalls() == 3
    node.sql_oneshot("SELECT test_custom_stats_fixed_reset()")
    assert fixed_numcalls(only_reset=True) == 0
