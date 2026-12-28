# Copyright (c) 2022-2026, PostgreSQL Global Development Group

"""Port of src/test/subscription/t/032_subscribe_use_index.pl.

Tests that a subscriber applying changes for a REPLICA IDENTITY FULL table
picks a usable index to find the tuple to update/delete instead of a
sequential scan: multi-column indexes, indexes on partitioned tables,
expression+column indexes, unique indexes, and hash indexes are used, while
expression-only, partial and invalid indexes are not. idx_scan counters in
pg_stat_all_indexes confirm which path was taken. Also checks that a change
whose apply straddles a DROP INDEX CONCURRENTLY of the replica identity index
is still applied through that index.
"""

import re

import pgpyt
import pytest
from pgpyt.libpq import LibpqError


def test_subscribe_use_index(create_pg):
    publisher = create_pg("publisher", allows_streaming="logical")
    subscriber = create_pg("subscriber")
    connstr = f"{publisher.connstr()} application_name=tap_sub"

    # =====================================================================
    # Subscription can use an index with multiple rows and columns.
    publisher.sql("CREATE TABLE test_replica_id_full (x int, y text)")
    publisher.sql("ALTER TABLE test_replica_id_full REPLICA IDENTITY FULL")
    subscriber.sql("CREATE TABLE test_replica_id_full (x int, y text)")
    subscriber.sql("CREATE INDEX test_replica_id_full_idx ON test_replica_id_full(x,y)")

    publisher.sql(
        "INSERT INTO test_replica_id_full SELECT (i%10), (i%10)::text FROM generate_series(0,10) i"
    )
    publisher.sql("CREATE PUBLICATION tap_pub_rep_full FOR TABLE test_replica_id_full")
    subscriber.sql(
        f"CREATE SUBSCRIPTION tap_sub_rep_full CONNECTION '{connstr}' "
        "PUBLICATION tap_pub_rep_full"
    )
    subscriber.wait_for_subscription_sync(publisher, "tap_sub")

    publisher.sql("DELETE FROM test_replica_id_full WHERE x IN (5, 6)")
    publisher.sql(
        "UPDATE test_replica_id_full SET x = 100, y = '200' WHERE x IN (1, 2)"
    )

    publisher.wait_for_catchup("tap_sub")
    subscriber.poll_query_until(
        "select (idx_scan = 4) from pg_stat_all_indexes "
        "where indexrelname = 'test_replica_id_full_idx'"
    )

    assert (
        subscriber.sql(
            "select count(*) from test_replica_id_full WHERE (x = 100 and y = '200')"
        )
        == 2
    ), "ensure subscriber has the correct data at the end of the test"
    assert (
        subscriber.sql("select count(*) from test_replica_id_full where x in (5, 6)")
        == 0
    ), "ensure subscriber has the correct data at the end of the test"

    publisher.sql("DROP PUBLICATION tap_pub_rep_full")
    publisher.sql("DROP TABLE test_replica_id_full")
    subscriber.sql("DROP SUBSCRIPTION tap_sub_rep_full")
    subscriber.sql("DROP TABLE test_replica_id_full")

    # =====================================================================
    # Subscription can use an index on partitioned tables.
    publisher.sql_batch(
        "CREATE TABLE users_table_part(user_id bigint, value_1 int, value_2 int) PARTITION BY RANGE (value_1)",
        "CREATE TABLE users_table_part_0 PARTITION OF users_table_part FOR VALUES FROM (0) TO (10)",
        "CREATE TABLE users_table_part_1 PARTITION OF users_table_part FOR VALUES FROM (10) TO (20)",
        "ALTER TABLE users_table_part REPLICA IDENTITY FULL",
        "ALTER TABLE users_table_part_0 REPLICA IDENTITY FULL",
        "ALTER TABLE users_table_part_1 REPLICA IDENTITY FULL",
    )
    subscriber.sql_batch(
        "CREATE TABLE users_table_part(user_id bigint, value_1 int, value_2 int) PARTITION BY RANGE (value_1)",
        "CREATE TABLE users_table_part_0 PARTITION OF users_table_part FOR VALUES FROM (0) TO (10)",
        "CREATE TABLE users_table_part_1 PARTITION OF users_table_part FOR VALUES FROM (10) TO (20)",
        "CREATE INDEX users_table_part_idx ON users_table_part(user_id, value_1)",
    )
    publisher.sql(
        "INSERT INTO users_table_part SELECT (i%100), (i%20), i FROM generate_series(0,100) i"
    )
    publisher.sql("CREATE PUBLICATION tap_pub_rep_full FOR TABLE users_table_part")
    subscriber.sql(
        f"CREATE SUBSCRIPTION tap_sub_rep_full CONNECTION '{connstr}' "
        "PUBLICATION tap_pub_rep_full"
    )
    subscriber.wait_for_subscription_sync(publisher, "tap_sub")

    publisher.sql("UPDATE users_table_part SET value_1 = 0 WHERE user_id = 4")
    publisher.sql("DELETE FROM users_table_part WHERE user_id = 1 and value_1 = 1")
    publisher.sql("DELETE FROM users_table_part WHERE user_id = 12 and value_1 = 12")

    publisher.wait_for_catchup("tap_sub")
    subscriber.poll_query_until(
        "select sum(idx_scan)=3 from pg_stat_all_indexes "
        "where indexrelname ilike 'users_table_part_%'"
    )

    assert (
        subscriber.sql("select sum(user_id+value_1+value_2) from users_table_part")
        == 10907
    ), "ensure subscriber has the correct data at the end of the test"
    assert (
        subscriber.sql(
            "select count(DISTINCT(user_id,value_1, value_2)) from users_table_part"
        )
        == 99
    ), "ensure subscriber has the correct data at the end of the test"

    publisher.sql("DROP PUBLICATION tap_pub_rep_full")
    publisher.sql("DROP TABLE users_table_part")
    subscriber.sql("DROP SUBSCRIPTION tap_sub_rep_full")
    subscriber.sql("DROP TABLE users_table_part")

    # =====================================================================
    # Subscription will not use expression-only or partial indexes.
    publisher.sql("CREATE TABLE people (firstname text, lastname text)")
    publisher.sql("ALTER TABLE people REPLICA IDENTITY FULL")
    subscriber.sql("CREATE TABLE people (firstname text, lastname text)")
    subscriber.sql(
        "CREATE INDEX people_names_expr_only ON people ((firstname || ' ' || lastname))"
    )
    subscriber.sql(
        "CREATE INDEX people_names_partial ON people(firstname) "
        "WHERE (firstname = 'first_name_1')"
    )
    publisher.sql(
        "INSERT INTO people SELECT 'first_name_' || i::text, 'last_name_' || i::text "
        "FROM generate_series(0,200) i"
    )
    publisher.sql("CREATE PUBLICATION tap_pub_rep_full FOR TABLE people")
    subscriber.sql(
        f"CREATE SUBSCRIPTION tap_sub_rep_full CONNECTION '{connstr}' "
        "PUBLICATION tap_pub_rep_full"
    )
    subscriber.wait_for_subscription_sync(publisher, "tap_sub")

    publisher.sql(
        "UPDATE people SET firstname = 'no-name' WHERE firstname = 'first_name_1'"
    )
    publisher.sql(
        "UPDATE people SET firstname = 'no-name' "
        "WHERE firstname = 'first_name_2' AND lastname = 'last_name_2'"
    )
    publisher.wait_for_catchup("tap_sub")
    assert (
        subscriber.sql(
            "select sum(idx_scan) from pg_stat_all_indexes "
            "where indexrelname IN ('people_names_expr_only', 'people_names_partial')"
        )
        == 0
    ), (
        "ensure subscriber tap_sub_rep_full updates two rows via seq. scan "
        "with index on expressions"
    )

    publisher.sql("DELETE FROM people WHERE firstname = 'first_name_3'")
    publisher.sql(
        "DELETE FROM people WHERE firstname = 'first_name_4' AND lastname = 'last_name_4'"
    )
    publisher.wait_for_catchup("tap_sub")
    assert (
        subscriber.sql(
            "select sum(idx_scan) from pg_stat_all_indexes "
            "where indexrelname IN ('people_names_expr_only', 'people_names_partial')"
        )
        == 0
    ), (
        "ensure subscriber tap_sub_rep_full updates two rows via seq. scan "
        "with index on expressions"
    )
    assert subscriber.sql("SELECT count(*) FROM people") == 199, (
        "ensure subscriber has the correct data at the end of the test"
    )

    publisher.sql("DROP PUBLICATION tap_pub_rep_full")
    publisher.sql("DROP TABLE people")
    subscriber.sql("DROP SUBSCRIPTION tap_sub_rep_full")
    subscriber.sql("DROP TABLE people")

    # =====================================================================
    # Subscription can use an index having both expressions and columns.
    publisher.sql("CREATE TABLE people (firstname text, lastname text)")
    publisher.sql("ALTER TABLE people REPLICA IDENTITY FULL")
    subscriber.sql("CREATE TABLE people (firstname text, lastname text)")
    subscriber.sql(
        "CREATE INDEX people_names ON people (firstname, lastname, (firstname || ' ' || lastname))"
    )
    publisher.sql(
        "INSERT INTO people SELECT 'first_name_' || i::text, 'last_name_' || i::text "
        "FROM generate_series(0, 20) i"
    )
    publisher.sql("CREATE PUBLICATION tap_pub_rep_full FOR TABLE people")
    subscriber.sql(
        f"CREATE SUBSCRIPTION tap_sub_rep_full CONNECTION '{connstr}' "
        "PUBLICATION tap_pub_rep_full"
    )
    subscriber.wait_for_subscription_sync(publisher, "tap_sub")

    publisher.sql(
        "UPDATE people SET firstname = 'no-name' WHERE firstname = 'first_name_1'"
    )
    publisher.sql("DELETE FROM people WHERE firstname = 'no-name'")
    publisher.wait_for_catchup("tap_sub")
    subscriber.poll_query_until(
        "select idx_scan=2 from pg_stat_all_indexes where indexrelname = 'people_names'"
    )

    assert subscriber.sql("SELECT count(*) FROM people") == 20, (
        "ensure subscriber has the correct data at the end of the test"
    )
    assert (
        subscriber.sql("SELECT count(*) FROM people WHERE firstname = 'no-name'") == 0
    ), "ensure subscriber has the correct data at the end of the test"

    # Drop the index with the expression; fall back to sequential scan.
    subscriber.sql("DROP INDEX people_names")
    publisher.sql("DELETE FROM people WHERE lastname = 'last_name_18'")
    publisher.wait_for_catchup("tap_sub")
    assert (
        subscriber.sql("SELECT count(*) FROM people WHERE lastname = 'last_name_18'")
        == 0
    ), "ensure subscriber has the correct data at the end of the test"

    publisher.sql("DROP PUBLICATION tap_pub_rep_full")
    publisher.sql("DROP TABLE people")
    subscriber.sql("DROP SUBSCRIPTION tap_sub_rep_full")
    subscriber.sql("DROP TABLE people")

    # =====================================================================
    # Null values and a missing column.
    publisher.sql("CREATE TABLE test_replica_id_full (x int)")
    publisher.sql("ALTER TABLE test_replica_id_full REPLICA IDENTITY FULL")
    subscriber.sql("CREATE TABLE test_replica_id_full (x int, y int)")
    subscriber.sql("CREATE INDEX test_replica_id_full_idx ON test_replica_id_full(x,y)")
    publisher.sql("CREATE PUBLICATION tap_pub_rep_full FOR TABLE test_replica_id_full")
    subscriber.sql(
        f"CREATE SUBSCRIPTION tap_sub_rep_full CONNECTION '{connstr}' "
        "PUBLICATION tap_pub_rep_full"
    )
    subscriber.wait_for_subscription_sync(publisher, "tap_sub")

    publisher.sql("INSERT INTO test_replica_id_full VALUES (1), (2), (3)")
    publisher.sql("UPDATE test_replica_id_full SET x = x + 1 WHERE x = 1")
    publisher.wait_for_catchup("tap_sub")
    subscriber.poll_query_until(
        "select idx_scan=1 from pg_stat_all_indexes "
        "where indexrelname = 'test_replica_id_full_idx'"
    )

    assert (
        subscriber.sql("select sum(x) from test_replica_id_full WHERE y IS NULL") == 7
    ), "ensure subscriber has the correct data at the end of the test"
    assert (
        subscriber.sql("select count(*) from test_replica_id_full WHERE y IS NULL") == 3
    ), "ensure subscriber has the correct data at the end of the test"

    publisher.sql("DROP PUBLICATION tap_pub_rep_full")
    publisher.sql("DROP TABLE test_replica_id_full")
    subscriber.sql("DROP SUBSCRIPTION tap_sub_rep_full")
    subscriber.sql("DROP TABLE test_replica_id_full")

    # =====================================================================
    # Unique index when pub/sub have different data: only 1 row updated.
    publisher.sql("CREATE TABLE test_replica_id_full (x int, y int)")
    publisher.sql("ALTER TABLE test_replica_id_full REPLICA IDENTITY FULL")
    subscriber.sql("CREATE TABLE test_replica_id_full (x int, y int)")
    subscriber.sql(
        "CREATE UNIQUE INDEX test_replica_id_full_idxy ON test_replica_id_full(x,y)"
    )
    publisher.sql(
        "INSERT INTO test_replica_id_full SELECT i, i FROM generate_series(0,21) i"
    )
    publisher.sql("CREATE PUBLICATION tap_pub_rep_full FOR TABLE test_replica_id_full")
    subscriber.sql(
        f"CREATE SUBSCRIPTION tap_sub_rep_full CONNECTION '{connstr}' "
        "PUBLICATION tap_pub_rep_full"
    )
    subscriber.wait_for_subscription_sync(publisher, "tap_sub")

    # Subscriber has extra duplicates for the y column.
    subscriber.sql(
        "INSERT INTO test_replica_id_full SELECT i+100, i FROM generate_series(0,21) i"
    )
    # Update only 1 row on the publisher; the subscriber updates exactly 1 even
    # though two tuples have y = 15.
    publisher.sql("UPDATE test_replica_id_full SET x = 2000 WHERE y = 15")
    publisher.wait_for_catchup("tap_sub")
    subscriber.poll_query_until(
        "select (idx_scan = 1) from pg_stat_all_indexes "
        "where indexrelname = 'test_replica_id_full_idxy'"
    )

    assert (
        subscriber.sql("SELECT count(*) FROM test_replica_id_full WHERE x = 2000") == 1
    ), "ensure subscriber has the correct data at the end of the test"

    publisher.sql("DROP PUBLICATION tap_pub_rep_full")
    publisher.sql("DROP TABLE test_replica_id_full")
    subscriber.sql("DROP SUBSCRIPTION tap_sub_rep_full")
    subscriber.sql("DROP TABLE test_replica_id_full")

    # =====================================================================
    # Subscription does not use an invalid index. A failed CREATE INDEX
    # CONCURRENTLY leaves behind a live but invalid index, which is not
    # required to contain every row.
    publisher.sql("CREATE TABLE test_invalid (x int, y int)")
    publisher.sql("ALTER TABLE test_invalid REPLICA IDENTITY FULL")
    subscriber.sql("CREATE TABLE test_invalid (x int, y int)")
    publisher.sql("INSERT INTO test_invalid SELECT i, i FROM generate_series(1,10) i")
    publisher.sql("CREATE PUBLICATION tap_pub_invalid FOR TABLE test_invalid")
    subscriber.sql(
        f"CREATE SUBSCRIPTION tap_sub_invalid CONNECTION '{connstr}' "
        "PUBLICATION tap_pub_invalid"
    )
    subscriber.wait_for_subscription_sync(publisher, "tap_sub")

    # The build fails on the y = 5 row.
    with pytest.raises(LibpqError, match="division by zero"):
        subscriber.sql(
            "CREATE INDEX CONCURRENTLY test_invalid_idx ON test_invalid (x, (1/(y-5)))"
        )
    assert (
        subscriber.sql(
            "SELECT indisvalid FROM pg_index "
            "WHERE indexrelid = 'test_invalid_idx'::regclass"
        )
        is False
    ), "and leaves an invalid index behind"

    publisher.sql("UPDATE test_invalid SET y = 99 WHERE x = 7")
    publisher.wait_for_catchup("tap_sub")
    assert subscriber.sql("SELECT y FROM test_invalid WHERE x = 7") == 99, (
        "ensure subscriber has the correct data at the end of the test"
    )

    publisher.sql("DROP PUBLICATION tap_pub_invalid")
    publisher.sql("DROP TABLE test_invalid")
    subscriber.sql("DROP SUBSCRIPTION tap_sub_invalid")
    subscriber.sql("DROP TABLE test_invalid")

    # =====================================================================
    # Subscription can use a hash index.
    publisher.sql("CREATE TABLE test_replica_id_full (x int, y text)")
    publisher.sql("ALTER TABLE test_replica_id_full REPLICA IDENTITY FULL")
    subscriber.sql("CREATE TABLE test_replica_id_full (x int, y text)")
    subscriber.sql(
        "CREATE INDEX test_replica_id_full_idx ON test_replica_id_full USING HASH (x)"
    )
    publisher.sql(
        "INSERT INTO test_replica_id_full SELECT i, (i%10)::text FROM generate_series(0,10) i"
    )
    publisher.sql("CREATE PUBLICATION tap_pub_rep_full FOR TABLE test_replica_id_full")
    subscriber.sql(
        f"CREATE SUBSCRIPTION tap_sub_rep_full CONNECTION '{connstr}' "
        "PUBLICATION tap_pub_rep_full"
    )
    subscriber.wait_for_subscription_sync(publisher, "tap_sub")

    publisher.sql("DELETE FROM test_replica_id_full WHERE x IN (5, 6)")
    publisher.sql(
        "UPDATE test_replica_id_full SET x = 100, y = '200' WHERE x IN (1, 2)"
    )
    publisher.wait_for_catchup("tap_sub")
    subscriber.poll_query_until(
        "select (idx_scan = 4) from pg_stat_all_indexes "
        "where indexrelname = 'test_replica_id_full_idx'"
    )

    assert (
        subscriber.sql(
            "select count(*) from test_replica_id_full WHERE (x = 100 and y = '200')"
        )
        == 2
    ), "ensure subscriber has the correct data at the end of the test"
    assert (
        subscriber.sql("select count(*) from test_replica_id_full where x in (5, 6)")
        == 0
    ), "ensure subscriber has the correct data at the end of the test"

    publisher.sql("DROP PUBLICATION tap_pub_rep_full")
    publisher.sql("DROP TABLE test_replica_id_full")
    subscriber.sql("DROP SUBSCRIPTION tap_sub_rep_full")
    subscriber.sql("DROP TABLE test_replica_id_full")


# DROP INDEX CONCURRENTLY clears indisvalid and indisreplident and commits that
# before waiting for the lock the apply worker holds, so the worker can be left
# holding an index the catalogs no longer call the replica identity. The drop
# gets no further while apply holds the table, so the index is still complete
# and still maintained, and the change must be applied through it rather than
# dropped as a missing-tuple conflict.
#
# REINDEX CONCURRENTLY reaches the same state by swapping a new index in, but
# the apply path is the same one, so it is not tested separately.
@pgpyt.require_injection_points()
def test_index_demoted_from_replica_identity(create_pg):
    publisher = create_pg("publisher_dropri", allows_streaming="logical")
    subscriber = create_pg("subscriber_dropri")
    connstr = f"{publisher.connstr()} application_name=dropri"

    subscriber.sql("CREATE EXTENSION injection_points")

    publisher.sql_batch(
        "CREATE TABLE test_dropri (x int NOT NULL, y int)",
        "CREATE UNIQUE INDEX test_dropri_ri ON test_dropri (x)",
        "ALTER TABLE test_dropri REPLICA IDENTITY USING INDEX test_dropri_ri",
        "INSERT INTO test_dropri SELECT i, i FROM generate_series(1,20) i",
        "CREATE PUBLICATION tap_pub_dropri FOR TABLE test_dropri",
    )
    subscriber.sql_batch(
        "CREATE TABLE test_dropri (x int NOT NULL, y int)",
        "CREATE UNIQUE INDEX test_dropri_ri ON test_dropri (x)",
        "ALTER TABLE test_dropri REPLICA IDENTITY USING INDEX test_dropri_ri",
    )
    subscriber.sql(
        f"CREATE SUBSCRIPTION tap_sub_dropri CONNECTION '{connstr}' "
        "PUBLICATION tap_pub_dropri"
    )
    subscriber.wait_for_subscription_sync(publisher, "dropri")

    # Let the worker take the index and stop before opening the relation's
    # indexes. The point is attached server-wide: the apply worker is not a
    # session this test can attach anything in.
    subscriber.sql(
        "SELECT injection_points_attach('apply-update-before-open-indices', 'wait')"
    )
    publisher.sql("UPDATE test_dropri SET y = 99 WHERE x = 7")
    subscriber.wait_for_event(
        "logical replication apply worker", "apply-update-before-open-indices"
    )

    # This commits the loss of the replica identity, leaving relreplident set
    # to 'i' with no index claiming to be that identity, then parks waiting
    # for the apply worker's lock on the table.
    log_offset = subscriber.current_log_position()
    drop = subscriber.connect().background_sql("DROP INDEX CONCURRENTLY test_dropri_ri")
    subscriber.poll_query_until(
        "SELECT count(*) = 0 FROM pg_index "
        "WHERE indrelid = 'test_dropri'::regclass AND indisreplident"
    )

    # Detach before waking, so the worker cannot park on the point again.
    subscriber.sql_batch(
        "SELECT injection_points_detach('apply-update-before-open-indices')",
        "SELECT injection_points_wakeup('apply-update-before-open-indices')",
    )

    # The straddling change goes through, found by the demoted index.
    publisher.wait_for_catchup("dropri")
    assert subscriber.sql("SELECT y FROM test_dropri WHERE x = 7") == 99, (
        "change straddling the drop is applied"
    )
    drop.result()

    # From the next change on, the relation map entry is rebuilt, finds no
    # replica identity, and apply stops with the usual error.
    publisher.sql("UPDATE test_dropri SET y = 123 WHERE x = 8")
    subscriber.poll_query_until(
        "SELECT apply_error_count > 0 FROM pg_stat_subscription_stats "
        "WHERE subname = 'tap_sub_dropri'"
    )
    assert re.search(
        r'logical replication target relation "public\.test_dropri" has neither '
        r"REPLICA IDENTITY index nor PRIMARY KEY",
        subscriber.log_since(log_offset),
    ), "and say why"

    # Give the relation a replica identity again and they resume.
    subscriber.sql_batch(
        "CREATE UNIQUE INDEX test_dropri_ri2 ON test_dropri (x)",
        "ALTER TABLE test_dropri REPLICA IDENTITY USING INDEX test_dropri_ri2",
    )
    publisher.wait_for_catchup("dropri")
    assert subscriber.sql("SELECT y FROM test_dropri WHERE x = 8") == 123, (
        "replication resumes"
    )
