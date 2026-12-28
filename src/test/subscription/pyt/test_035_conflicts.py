# Copyright (c) 2025-2026, PostgreSQL Global Development Group

"""Port of src/test/subscription/t/035_conflicts.pl.

Conflict detection in logical replication: multiple_unique_conflicts on
INSERT/UPDATE (including on a leaf partition), and — in a bidirectional A<->B
setup with retain_dead_tuples — delete_origin_differs, update_deleted and
update_missing conflicts and what the conflict log table records for them, the
pg_conflict_detection slot and its xmin advancement (also across databases),
the rules around enabling retain_dead_tuples, that dead tuples are retained
until concurrent remote transactions are flushed (including a publisher
transaction held at the commit-after-delay-checkpoint injection point), and
that retention stops/resumes with max_retention_duration. Finally, the
restrictions on conflict log tables: no ALTER TABLE, skipped by ALTER TABLE
ALL IN TABLESPACE, and not droppable while prepared transactions exist.
"""

import re

import pytest
from pgpyt.libpq import LibpqError, PostgresInfo, PostgresNotice, PostgresWarning

RETENTION_WARNING = (
    "deleted rows to detect conflicts would not be removed until the "
    "subscription is enabled"
)


def disable_retaining_sub(node, subname):
    """Disable a subscription that retains dead tuples, which warns."""
    with pytest.warns(PostgresWarning, match=RETENTION_WARNING):
        node.sql(f"ALTER SUBSCRIPTION {subname} DISABLE")
    node.poll_query_until(
        "SELECT count(*) = 0 FROM pg_stat_activity "
        "WHERE backend_type = 'logical replication apply worker'"
    )


def test_conflicts(create_pg):
    # Prepared transactions are needed by the two_phase tests at the end.
    publisher = create_pg(
        "publisher",
        allows_streaming="logical",
        conf={"max_prepared_transactions": 10},
    )
    subscriber = create_pg(
        "subscriber",
        allows_streaming="logical",
        conf={"max_prepared_transactions": 10},
    )

    publisher.sql(
        "CREATE TABLE conf_tab (a int PRIMARY KEY, b int UNIQUE, c int UNIQUE)"
    )
    publisher.sql(
        "CREATE TABLE conf_tab_2 (a int PRIMARY KEY, b int UNIQUE, c int UNIQUE)"
    )
    subscriber.sql(
        "CREATE TABLE conf_tab (a int PRIMARY key, b int UNIQUE, c int UNIQUE)"
    )
    subscriber.sql_batch(
        "CREATE TABLE conf_tab_2 (a int PRIMARY KEY, b int, c int, unique(a,b)) PARTITION BY RANGE (a)",
        "CREATE TABLE conf_tab_2_p1 PARTITION OF conf_tab_2 FOR VALUES FROM (MINVALUE) TO (100)",
    )

    connstr = publisher.connstr()
    publisher.sql("CREATE PUBLICATION pub_tab FOR TABLE conf_tab, conf_tab_2")
    subscriber.sql(
        f"CREATE SUBSCRIPTION sub_tab "
        f"CONNECTION '{connstr} application_name=sub_tab' PUBLICATION pub_tab "
        f"WITH (conflict_log_destination=all)"
    )
    subscriber.wait_for_subscription_sync(publisher, "sub_tab")

    publisher.sql("INSERT INTO conf_tab VALUES (1,1,1)")
    subscriber.sql("INSERT INTO conf_tab VALUES (2,2,2), (3,3,3), (4,4,4)")

    # --- multiple_unique_conflicts on INSERT ---------------------------------
    offset = subscriber.current_log_position()
    publisher.sql("INSERT INTO conf_tab VALUES (2,3,4)")
    subscriber.wait_for_log(
        r'conflict detected on relation "public.conf_tab": conflict=multiple_unique_conflicts.*\n'
        r".*Could not apply remote change: remote row \(2, 3, 4\).*\n"
        r'.*Key already exists in unique index "conf_tab_pkey", modified in transaction .*: '
        r"key \(a\)=\(2\), local row \(2, 2, 2\).*\n"
        r'.*Key already exists in unique index "conf_tab_b_key", modified in transaction .*: '
        r"key \(b\)=\(3\), local row \(3, 3, 3\).*\n"
        r'.*Key already exists in unique index "conf_tab_c_key", modified in transaction .*: '
        r"key \(c\)=\(4\), local row \(4, 4, 4\)\.",
        offset,
    )

    # ERROR-level conflicts halt replication and are only reported to the
    # server log, so the conflict log table (CLT) stays empty.
    subid = subscriber.sql("SELECT oid FROM pg_subscription WHERE subname = 'sub_tab'")
    clt = f"pg_conflict.pg_conflict_log_{subid}"
    assert subscriber.sql(f"SELECT count(*) FROM {clt}") == 0, (
        "multiple_unique_conflicts is not logged into conflict log table"
    )
    subscriber.sql("TRUNCATE conf_tab")

    # --- multiple_unique_conflicts on UPDATE ---------------------------------
    publisher.sql("INSERT INTO conf_tab VALUES (5,5,5)")
    subscriber.sql("INSERT INTO conf_tab VALUES (6,6,6), (7,7,7), (8,8,8)")
    offset = subscriber.current_log_position()
    publisher.sql("UPDATE conf_tab set a=6, b=7, c=8 where a=5")
    subscriber.wait_for_log(
        r'conflict detected on relation "public.conf_tab": conflict=multiple_unique_conflicts.*\n'
        r".*Could not apply remote change: remote row \(6, 7, 8\), replica identity \(a\)=\(5\).*\n"
        r'.*Key already exists in unique index "conf_tab_pkey", modified in transaction .*: '
        r"key \(a\)=\(6\), local row \(6, 6, 6\).*\n"
        r'.*Key already exists in unique index "conf_tab_b_key", modified in transaction .*: '
        r"key \(b\)=\(7\), local row \(7, 7, 7\).*\n"
        r'.*Key already exists in unique index "conf_tab_c_key", modified in transaction .*: '
        r"key \(c\)=\(8\), local row \(8, 8, 8\)\.",
        offset,
    )
    assert subscriber.sql(f"SELECT count(*) FROM {clt}") == 0, (
        "multiple_unique_conflicts during UPDATE is not logged into conflict log table"
    )
    subscriber.sql("TRUNCATE conf_tab")

    # --- multiple_unique_conflicts on INSERT into a leaf partition -----------
    subscriber.sql("INSERT INTO conf_tab_2 VALUES (55,2,3)")
    offset = subscriber.current_log_position()
    publisher.sql("INSERT INTO conf_tab_2 VALUES (55,2,3)")
    subscriber.wait_for_log(
        r'conflict detected on relation "public.conf_tab_2_p1": conflict=multiple_unique_conflicts.*\n'
        r".*Could not apply remote change: remote row \(55, 2, 3\).*\n"
        r'.*Key already exists in unique index "conf_tab_2_p1_pkey", modified in transaction .*: '
        r"key \(a\)=\(55\), local row \(55, 2, 3\).*\n"
        r'.*Key already exists in unique index "conf_tab_2_p1_a_b_key", modified in transaction .*: '
        r"key \(a, b\)=\(55, 2\), local row \(55, 2, 3\)\.",
        offset,
    )

    # ===== bidirectional replication A <-> B ================================
    node_A = publisher
    node_B = subscriber
    # track_commit_timestamp to detect origin-difference conflicts.
    node_A.append_conf(
        track_commit_timestamp=True, autovacuum=False, log_min_messages="debug2"
    )
    node_A.pg_ctl("restart")
    node_B.append_conf(track_commit_timestamp=True)
    node_B.pg_ctl("restart")

    node_A.sql("CREATE TABLE tab (a int PRIMARY KEY, b int)")
    node_B.sql("CREATE TABLE tab (a int PRIMARY KEY, b int)")

    subname_AB = "tap_sub_a_b"
    subname_BA = "tap_sub_b_a"

    node_A_connstr = node_A.connstr()
    node_A.sql("CREATE PUBLICATION tap_pub_A FOR TABLE tab")
    node_B.sql(
        f"CREATE SUBSCRIPTION {subname_BA} "
        f"CONNECTION '{node_A_connstr} application_name={subname_BA}' "
        "PUBLICATION tap_pub_A WITH (origin = none, retain_dead_tuples = true, "
        "conflict_log_destination = 'all')"
    )

    node_B_connstr = node_B.connstr()
    node_B.sql("CREATE PUBLICATION tap_pub_B FOR TABLE tab")
    node_A.sql(
        f"CREATE SUBSCRIPTION {subname_AB} "
        f"CONNECTION '{node_B_connstr} application_name={subname_AB}' "
        "PUBLICATION tap_pub_B WITH (origin = none, copy_data = off, "
        "conflict_log_destination = 'all')"
    )

    node_A.wait_for_subscription_sync(node_B, subname_AB)
    node_B.wait_for_subscription_sync(node_A, subname_BA)

    # The conflict-detection slot exists on Node B with a valid xmin.
    assert node_B.poll_query_until(
        "SELECT xmin IS NOT NULL from pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), "the xmin value of slot 'pg_conflict_detection' is valid on Node B"

    # --- retain_dead_tuples can only be enabled for disabled subscriptions ---
    with pytest.raises(
        LibpqError,
        match=r'cannot set option "retain_dead_tuples" for enabled subscription',
    ):
        node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} SET (retain_dead_tuples = true)")

    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} DISABLE")
    node_A.poll_query_until(
        "SELECT count(*) = 0 FROM pg_stat_activity "
        "WHERE backend_type = 'logical replication apply worker'"
    )
    with pytest.warns(
        PostgresNotice,
        match="deleted rows to detect conflicts would not be removed until the subscription is enabled",
    ):
        node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} SET (retain_dead_tuples = true)")
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} ENABLE")

    assert node_A.poll_query_until(
        "SELECT xmin IS NOT NULL from pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), "the xmin value of slot 'pg_conflict_detection' is valid on Node A"

    # --- WARNING when changing origin to ANY with retain_dead_tuples ---------
    with pytest.warns(
        PostgresWarning,
        match='subscription "tap_sub_a_b" enabled retain_dead_tuples but might not '
        "reliably detect conflicts for changes from different origins",
    ):
        node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} SET (origin = any)")
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} SET (origin = none)")

    # --- dead tuples retained until remote txns flushed; update_deleted ------
    node_A.sql("INSERT INTO tab VALUES (1, 1), (2, 2)")
    node_A.wait_for_catchup(subname_BA)
    assert node_B.sql("SELECT * FROM tab") == [(1, 1), (2, 2)], (
        "check replicated insert on node B"
    )

    disable_retaining_sub(node_A, subname_AB)

    log_location = node_B.current_log_position()
    node_B.sql("UPDATE tab SET b = 3 WHERE a = 1")
    node_A.sql("DELETE FROM tab WHERE a = 1")
    with pytest.warns(PostgresInfo, match="1 are dead but not yet removable"):
        node_A.sql("VACUUM (verbose) public.tab")

    node_A.wait_for_catchup(subname_BA)
    assert re.search(
        r'conflict detected on relation "public.tab": conflict=delete_origin_differs.*\n'
        r".*DETAIL:.* Deleting the row that was modified locally in transaction [0-9]+ at .*: "
        r"local row \(1, 3\), replica identity \(a\)=\(1\)\.",
        node_B.log_since(log_location),
    ), "delete target row was modified in tab"

    subid_BA = node_B.sql(
        f"SELECT oid FROM pg_subscription WHERE subname = '{subname_BA}'"
    )
    clt_BA = f"pg_conflict.pg_conflict_log_{subid_BA}"
    assert node_B.poll_query_until(
        f"SELECT count(*) > 0 FROM {clt_BA} WHERE conflict_type = 'delete_origin_differs'"
    ), "delete_origin_differs logged into CLT on Node B"
    assert node_B.sql(
        "SELECT replica_identity_full, replica_identity::text, "
        "(local_conflicts[1]->>'xid') IS NOT NULL "
        f"FROM {clt_BA} WHERE conflict_type = 'delete_origin_differs'"
    ) == (False, '{"a":"1"}', True), (
        "delete_origin_differs records RI key columns and local conflict xid"
    )

    log_location = node_A.current_log_position()
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} ENABLE")
    node_B.wait_for_catchup(subname_AB)
    assert re.search(
        r'conflict detected on relation "public.tab": conflict=update_deleted.*\n'
        r".*DETAIL:.* Could not find the row to be updated: remote row \(1, 3\), "
        r"replica identity \(a\)=\(1\).\n"
        r".*The row to be updated was deleted locally in transaction [0-9]+ at .*",
        node_A.log_since(log_location),
    ), "update target row was deleted in tab"

    subid_AB = node_A.sql(
        f"SELECT oid FROM pg_subscription WHERE subname = '{subname_AB}'"
    )
    clt_AB = f"pg_conflict.pg_conflict_log_{subid_AB}"
    assert node_A.poll_query_until(
        f"SELECT count(*) > 0 FROM {clt_AB} WHERE conflict_type = 'update_deleted'"
    ), "update_deleted logged into CLT on Node A"
    assert node_A.sql(
        "SELECT replica_identity_full, replica_identity::text, "
        "(local_conflicts[1]->>'xid') IS NOT NULL "
        f"FROM {clt_AB} WHERE conflict_type = 'update_deleted'"
    ) == (False, '{"a":"1"}', True), (
        "update_deleted records RI key columns and local conflict xid"
    )

    next_xid = node_A.sql("SELECT txid_current() + 1")
    assert node_A.poll_query_until(
        f"SELECT xmin = {next_xid} from pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), "the xmin value of slot 'pg_conflict_detection' is updated on Node A"

    # --- deleted tuple reachable via sequential scan (REPLICA IDENTITY FULL) -
    node_A.sql("ALTER TABLE tab REPLICA IDENTITY FULL")
    node_B.sql("ALTER TABLE tab REPLICA IDENTITY FULL")
    node_A.sql("ALTER TABLE tab DROP CONSTRAINT tab_pkey")
    disable_retaining_sub(node_A, subname_AB)
    node_B.sql("UPDATE tab SET b = 4 WHERE a = 2")
    node_A.sql("DELETE FROM tab WHERE a = 2")

    log_location = node_A.current_log_position()
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} ENABLE")
    node_B.wait_for_catchup(subname_AB)
    assert re.search(
        r'conflict detected on relation "public.tab": conflict=update_deleted.*\n'
        r".*DETAIL:.* Could not find the row to be updated: remote row \(2, 4\), "
        r"replica identity full \(2, 2\).*\n"
        r".*The row to be updated was deleted locally in transaction [0-9]+ at .*",
        node_A.log_since(log_location),
    ), "update target row was deleted in tab"
    assert node_A.sql(
        "SELECT replica_identity_full, replica_identity IS NULL, "
        "(local_conflicts[1]->>'xid') IS NOT NULL "
        f"FROM {clt_AB} WHERE replica_identity_full = true"
    ) == (True, True, True), (
        "update_deleted with REPLICA IDENTITY FULL sets replica_identity_full=true "
        "and replica_identity=NULL"
    )

    # --- the replica identity is not recorded through a user-defined cast ---
    # Each key value is formatted with its type's output function, as in the
    # server log. Calling a user-defined cast to json would run user code the
    # apply worker otherwise never calls, and its output could be arbitrarily
    # large (even over the 1GB column limit) for a tiny key.
    cast_ddl = (
        "CREATE TYPE ri_color AS ENUM ('red', 'green')",
        (
            "CREATE FUNCTION ri_color_to_json(ri_color) RETURNS json "
            "AS $$ SELECT '\"cast-was-used\"'::json $$ LANGUAGE sql IMMUTABLE"
        ),
        "CREATE CAST (ri_color AS json) WITH FUNCTION ri_color_to_json(ri_color)",
        "CREATE TABLE tab_cast (a ri_color PRIMARY KEY, b int)",
    )
    node_A.sql_batch(*cast_ddl)
    node_B.sql_batch(*cast_ddl)
    node_A.sql("ALTER PUBLICATION tap_pub_A ADD TABLE tab_cast")
    node_B.sql(f"ALTER SUBSCRIPTION {subname_BA} REFRESH PUBLICATION")
    node_B.wait_for_subscription_sync(node_A, subname_BA)

    # Remove the replicated row locally, so the remote delete can't find it
    # and the replica identity gets recorded.
    node_A.sql("INSERT INTO tab_cast VALUES ('red', 1)")
    node_A.wait_for_catchup(subname_BA)
    node_B.sql("DELETE FROM tab_cast")
    node_A.sql("DELETE FROM tab_cast WHERE a = 'red'")
    node_A.wait_for_catchup(subname_BA)

    assert node_B.poll_query_until(
        f"SELECT count(*) > 0 FROM {clt_BA} WHERE relname = 'tab_cast'"
    ), "delete_missing on tab_cast logged into CLT on Node B"
    assert (
        node_B.sql(
            f"SELECT replica_identity::text FROM {clt_BA} WHERE relname = 'tab_cast'"
        )
        == '{"a":"red"}'
    ), "replica identity is rendered by the type output function, not by a cast"

    # Later tests subscribe to tap_pub_A from another database, which has no
    # tab_cast.
    node_A.sql("ALTER PUBLICATION tap_pub_A DROP TABLE tab_cast")
    node_B.sql(f"ALTER SUBSCRIPTION {subname_BA} REFRESH PUBLICATION")
    for node in (node_A, node_B):
        node.sql_batch("DROP TABLE tab_cast", "DROP TYPE ri_color CASCADE")

    # --- an oversized replica identity value is replaced by a marker ---------
    for node in (node_A, node_B):
        node.sql("CREATE TABLE tab_big (a text PRIMARY KEY, b int)")
    node_A.sql("ALTER PUBLICATION tap_pub_A ADD TABLE tab_big")
    node_B.sql(f"ALTER SUBSCRIPTION {subname_BA} REFRESH PUBLICATION")
    node_B.wait_for_subscription_sync(node_A, subname_BA)

    # One key at the cap (64kB), recorded verbatim, and one over it, omitted.
    node_A.sql_batch(
        "INSERT INTO tab_big VALUES (repeat('s', 65536), 1)",
        "INSERT INTO tab_big VALUES (repeat('L', 65537), 2)",
    )
    node_A.wait_for_catchup(subname_BA)
    node_B.sql("DELETE FROM tab_big")
    node_A.sql("DELETE FROM tab_big")
    node_A.wait_for_catchup(subname_BA)

    assert node_B.poll_query_until(
        f"SELECT count(*) = 2 FROM {clt_BA} WHERE relname = 'tab_big'"
    ), "both delete_missing conflicts on tab_big logged into CLT"
    assert node_B.sql(
        "SELECT has_omitted_values, length(replica_identity->>'a') "
        f"FROM {clt_BA} WHERE relname = 'tab_big' AND NOT has_omitted_values"
    ) == (False, 65536), "a replica identity value at the cap is recorded verbatim"
    assert node_B.sql(
        "SELECT has_omitted_values, replica_identity->'a'->>'omitted', "
        "replica_identity->'a'->>'length' "
        f"FROM {clt_BA} WHERE relname = 'tab_big' AND has_omitted_values"
    ) == (True, "true", "65537"), (
        "an oversized replica identity value is replaced by a marker recording its length"
    )

    node_A.sql("ALTER PUBLICATION tap_pub_A DROP TABLE tab_big")
    node_B.sql(f"ALTER SUBSCRIPTION {subname_BA} REFRESH PUBLICATION")
    node_A.sql("DROP TABLE tab_big")
    node_B.sql("DROP TABLE tab_big")

    # --- a deferrable primary key doesn't match deleted tuples ---------------
    # Such a key can't serve as replica identity, so the sequential scan for
    # deleted tuples must compare the whole tuple: a deleted row that only
    # shares the key value is no update_deleted. tab_defer is only published
    # from node B, without an initial copy, so node A never has its row and
    # node A's local changes aren't sent back.
    node_B.sql_batch(
        "CREATE TABLE tab_defer (a int, b int)",
        "ALTER TABLE tab_defer REPLICA IDENTITY FULL",
        "INSERT INTO tab_defer VALUES (1, 1)",
    )
    node_A.sql("CREATE TABLE tab_defer (a int, b int)")
    node_B.sql("ALTER PUBLICATION tap_pub_B ADD TABLE tab_defer")
    node_A.sql(
        f"ALTER SUBSCRIPTION {subname_AB} REFRESH PUBLICATION WITH (copy_data = false)"
    )
    node_A.wait_for_subscription_sync(node_B, subname_AB)

    disable_retaining_sub(node_A, subname_AB)

    # The primary key is created after the conflict detection slot's xmin, so
    # it can't be used to find deleted tuples and a sequential scan is used.
    node_A.sql_batch(
        "ALTER TABLE tab_defer ADD PRIMARY KEY (a) DEFERRABLE",
        "INSERT INTO tab_defer VALUES (1, 10)",
        "DELETE FROM tab_defer WHERE a = 1",
    )
    node_B.sql("UPDATE tab_defer SET b = 2 WHERE a = 1")

    log_location = node_A.current_log_position()
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} ENABLE")
    node_B.wait_for_catchup(subname_AB)
    assert re.search(
        r'conflict detected on relation "public.tab_defer": conflict=update_missing.*\n'
        r".*DETAIL:.* Could not find the row to be updated: remote row \(1, 2\), "
        r"replica identity full \(1, 1\)",
        node_A.log_since(log_location),
    ), "deleted row matching only the deferrable primary key is not update_deleted"

    node_B.sql("ALTER PUBLICATION tap_pub_B DROP TABLE tab_defer")
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} REFRESH PUBLICATION")
    node_A.sql("DROP TABLE tab_defer")
    node_B.sql("DROP TABLE tab_defer")

    # --- a lossy replica identity index candidate is rechecked ---------------
    # A GiST index on a multirange only stores the bounding range. Node B
    # updates a row node A never had, while node A locally deleted a different
    # row with the same bounding range. Without a recheck that deleted row
    # would be taken as the update target, and the conflict misreported as
    # update_deleted instead of update_missing. The conflict log table is
    # checked too, because the key's GiST opclass has an opckeytype (anyrange)
    # that differs from the value's type.
    node_B.sql_batch(
        "CREATE TABLE tab_mr (id int4multirange, valid_at daterange, v int)",
        "ALTER TABLE tab_mr REPLICA IDENTITY FULL",
        "INSERT INTO tab_mr VALUES ('{[1,5)}', '[2000-01-01,2010-01-01)', 1)",
        "ALTER PUBLICATION tap_pub_B ADD TABLE tab_mr",
    )
    # The index must exist before the slot's xmin is pinned below, so it can
    # be used to find deleted tuples.
    node_A.sql(
        "CREATE TABLE tab_mr (id int4multirange, valid_at daterange, v int, "
        "PRIMARY KEY (id, valid_at WITHOUT OVERLAPS))"
    )
    node_A.sql(
        f"ALTER SUBSCRIPTION {subname_AB} REFRESH PUBLICATION WITH (copy_data = false)"
    )
    node_A.wait_for_subscription_sync(node_B, subname_AB)

    # An open transaction with an assigned xid keeps the slot's xmin from
    # advancing, so the row deleted below stays recently dead regardless of
    # timing.
    holder = node_A.connect()
    holder.sql("BEGIN")
    pinned_xid = holder.sql("SELECT txid_current()")
    assert node_A.poll_query_until(
        f"SELECT xmin = {pinned_xid} FROM pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), f"conflict detection slot xmin pinned at {pinned_xid}"

    node_A.sql_batch(
        "INSERT INTO tab_mr VALUES ('{[1,2),[3,5)}', '[2000-01-01,2010-01-01)', 9)",
        "DELETE FROM tab_mr WHERE id = '{[1,2),[3,5)}'",
    )

    log_location = node_A.current_log_position()
    node_B.sql("UPDATE tab_mr SET v = 2 WHERE id = '{[1,5)}'")
    node_B.wait_for_catchup(subname_AB)
    logfile = node_A.log_since(log_location)
    assert re.search(
        r'conflict detected on relation "public.tab_mr": conflict=update_missing.*\n'
        r".*DETAIL:.* Could not find the row to be updated: remote row "
        + re.escape("({[1,5)}, [2000-01-01,2010-01-01), 2), replica identity ")
        + re.escape("(id, valid_at)=({[1,5)}, [2000-01-01,2010-01-01))"),
        logfile,
    ), "update target reported as missing"
    assert not re.search(
        r'conflict detected on relation "public.tab_mr": conflict=update_deleted',
        logfile,
    ), "deleted row sharing the bounding range is not reported as update_deleted"
    assert (
        node_A.sql(
            f"SELECT replica_identity::text FROM {clt_AB} "
            "WHERE relname = 'tab_mr' AND conflict_type = 'update_missing'"
        )
        == '{"id":"{[1,5)}","valid_at":"[2000-01-01,2010-01-01)"}'
    ), "replica identity of a multirange key recorded in the conflict log table"

    holder.sql("COMMIT")
    holder.close()
    node_B.sql("ALTER PUBLICATION tap_pub_B DROP TABLE tab_mr")
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} REFRESH PUBLICATION")
    node_A.sql("DROP TABLE tab_mr")
    node_B.sql("DROP TABLE tab_mr")

    # --- xmin advances when the subscription has no tables -------------------
    node_B.sql("ALTER PUBLICATION tap_pub_B DROP TABLE tab")
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} REFRESH PUBLICATION")
    next_xid = node_A.sql("SELECT txid_current() + 1")
    assert node_A.poll_query_until(
        f"SELECT xmin = {next_xid} from pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), "the xmin value of slot 'pg_conflict_detection' is updated on Node A"

    node_B.sql("ALTER PUBLICATION tap_pub_B ADD TABLE tab")
    node_A.sql(
        f"ALTER SUBSCRIPTION {subname_AB} REFRESH PUBLICATION WITH (copy_data = false)"
    )

    # --- DELAY_CHKPT_IN_COMMIT keeps deleted tuples (injection point) --------
    injection_points_supported = node_B.sql(
        "SELECT count(*) > 0 FROM pg_available_extensions WHERE name = 'injection_points'"
    )
    if injection_points_supported:
        node_B.append_conf(
            shared_preload_libraries="injection_points", max_prepared_transactions=1
        )
        node_B.pg_ctl("restart")

        # Test one-way replication only.
        disable_retaining_sub(node_B, subname_BA)
        node_B.sql_batch("TRUNCATE tab", "INSERT INTO tab VALUES(1, 1)")
        node_B.wait_for_catchup(subname_AB)

        node_B.sql_batch(
            "CREATE EXTENSION injection_points",
            "SELECT injection_points_attach('commit-after-delay-checkpoint', 'wait')",
        )

        # Background session that pauses at the injection point during commit.
        pub_session = node_B.connect()
        pub_session.sql_batch(
            "BEGIN",
            "UPDATE tab SET b = 2 WHERE a = 1",
            "PREPARE TRANSACTION 'txn_with_later_commit_ts'",
        )
        commit_future = pub_session.background_sql(
            "COMMIT PREPARED 'txn_with_later_commit_ts'"
        )
        node_B.wait_for_event("client backend", "commit-after-delay-checkpoint")
        assert node_B.sql("SELECT * FROM tab WHERE a = 1") == (1, 1), (
            "publisher sees the old row"
        )

        # Delete on the subscriber; the row must be retained because of the
        # publisher transaction marked DELAY_CHKPT_IN_COMMIT.
        node_A.sql("DELETE FROM tab WHERE a = 1")
        sub_ts = node_A.sql("SELECT timestamp FROM pg_last_committed_xact()")

        # The apply worker repeatedly requests publisher status while waiting.
        log_location = node_A.current_log_position()
        node_A.wait_for_log(r"sending publisher status request message", log_location)
        log_location = node_A.current_log_position()
        node_A.wait_for_log(r"sending publisher status request message", log_location)

        with pytest.warns(PostgresInfo, match="1 are dead but not yet removable"):
            node_A.sql("VACUUM (verbose) public.tab")

        log_location = node_A.current_log_position()
        # Wake up the injection point so the prepared transaction commits.
        node_B.sql_batch(
            "SELECT injection_points_wakeup('commit-after-delay-checkpoint')",
            "SELECT injection_points_detach('commit-after-delay-checkpoint')",
        )
        commit_future.result()
        pub_session.close()

        assert node_B.sql("SELECT * FROM tab WHERE a = 1") == (1, 2), (
            "publisher sees the new row"
        )
        node_B.wait_for_catchup(subname_AB)
        assert re.search(
            r'conflict detected on relation "public.tab": conflict=update_deleted.*\n'
            r".*DETAIL:.* Could not find the row to be updated: remote row \(1, 2\), "
            r"replica identity full \(1, 1\).*\n"
            r".*The row to be updated was deleted locally in transaction [0-9]+ at .*",
            node_A.log_since(log_location),
        ), "update target row was deleted in tab"

        next_xid = node_A.sql("SELECT txid_current() + 1")
        assert node_A.poll_query_until(
            f"SELECT xmin = {next_xid} from pg_replication_slots "
            "WHERE slot_name = 'pg_conflict_detection'"
        ), "the xmin value of slot 'pg_conflict_detection' is updated on subscriber"

        pub_ts = node_B.sql("SELECT pg_xact_commit_timestamp(xmin) from tab where a=1")
        # The publisher UPDATE's commit timestamp is assigned after marking
        # DELAY_CHKPT_IN_COMMIT, so it is >= the subscriber DELETE's timestamp.
        assert (
            node_B.sql(f"SELECT '{pub_ts}'::timestamp >= '{sub_ts}'::timestamp") is True
        ), "pub UPDATE's timestamp is later than that of sub's DELETE"

        node_B.sql(f"ALTER SUBSCRIPTION {subname_BA} ENABLE")

    # --- retention stops past max_retention_duration -------------------------
    node_B.sql("SELECT * FROM pg_create_physical_replication_slot('blocker')")
    node_B.append_conf(synchronized_standby_slots="blocker")
    node_B.pg_ctl("reload")

    # Enabling failover activates synchronized_standby_slots.
    with pytest.warns(PostgresWarning, match=RETENTION_WARNING):
        node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} DISABLE")
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} SET (failover = true)")
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} ENABLE")

    node_B.sql("INSERT INTO tab VALUES (5, 5)")
    node_A.sql("SELECT txid_current() + 1")  # advance xid to trigger a cycle

    offset = node_A.current_log_position()
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} SET (max_retention_duration = 1)")
    node_A.wait_for_log(
        r'logical replication worker for subscription "tap_sub_a_b" has stopped '
        r"retaining the information for detecting conflicts",
        offset,
    )
    assert node_A.poll_query_until(
        "SELECT xmin IS NULL from pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), "the xmin value of slot 'pg_conflict_detection' is invalid on Node A"
    assert (
        node_A.sql(
            f"SELECT subretentionactive FROM pg_subscription WHERE subname='{subname_AB}'"
        )
        is False
    ), "retention is inactive"

    # --- retention resumes when max_retention_duration set to 0 --------------
    offset = node_A.current_log_position()
    node_A.sql(f"ALTER SUBSCRIPTION {subname_AB} SET (max_retention_duration = 0)")
    # Drop the blocker after setting 0 so resumption is immediate.
    node_B.sql("SELECT * FROM pg_drop_replication_slot('blocker')")
    node_B.adjust_conf(synchronized_standby_slots="")
    node_B.pg_ctl("reload")
    node_A.wait_for_log(
        r'logical replication worker for subscription "tap_sub_a_b" will resume '
        r"retaining the information for detecting conflicts\n"
        r".*DETAIL:.* Retention is re-enabled because max_retention_duration has been "
        r"set to unlimited.*",
        offset,
    )
    assert node_A.poll_query_until(
        "SELECT xmin IS NOT NULL from pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), "the xmin value of slot 'pg_conflict_detection' is valid on Node A"
    assert (
        node_A.sql(
            f"SELECT subretentionactive FROM pg_subscription WHERE subname='{subname_AB}'"
        )
        is True
    ), "retention is active"

    # --- slot xmin is re-initialized for a newly retaining database ----------
    # The slot's xmin is advanced according to the per-database horizons of
    # the databases seen so far. Without re-initialization, a worker started
    # in a newly retaining database whose oldest active xid is older would be
    # seeded with a value newer than its database's horizon.
    node_B.sql("CREATE DATABASE dbb")
    node_B.sql_oneshot("CREATE TABLE tab (a int PRIMARY KEY, b int)", dbname="dbb")

    # Pin dbb's oldest active xid with an open transaction.
    dbb_session = node_B.connect(dbname="dbb")
    dbb_session.sql_batch("BEGIN", "SELECT txid_current()")

    # Only the apply worker in postgres drives the slot's xmin here, and
    # postgres has no old transaction running, so it advances past dbb's.
    slot_xmin_at_least = (
        "SELECT xmin::text::bigint >= {} FROM pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    )
    next_xid = node_B.sql("SELECT txid_current() + 1")
    assert node_B.poll_query_until(slot_xmin_at_least.format(next_xid)), (
        "slot xmin advanced past the transaction ID pinned in dbb"
    )

    # The launcher must re-initialize the slot's xmin before launching dbb's
    # apply worker.
    subname_BA2 = "tap_sub_b_a2"
    # Node A's tab is also written to by tap_sub_a_b.
    with pytest.warns(
        PostgresWarning,
        match=f'subscription "{subname_BA2}" requested copy_data with origin = NONE '
        "but might copy data that had a different origin",
    ):
        node_B.sql_oneshot(
            f"CREATE SUBSCRIPTION {subname_BA2} "
            f"CONNECTION '{node_A_connstr} application_name={subname_BA2}' "
            "PUBLICATION tap_pub_A WITH (retain_dead_tuples = true, origin = none)",
            dbname="dbb",
        )
    node_B.wait_for_subscription_sync(node_A, subname_BA2, dbname="dbb")
    assert node_B.poll_query_until(
        f"SELECT xmin::text::bigint < {next_xid} FROM pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), "slot xmin regressed to the horizon pinned in dbb"

    dbb_session.sql("COMMIT")
    dbb_session.close()
    next_xid = node_B.sql("SELECT txid_current() + 1")
    assert node_B.poll_query_until(slot_xmin_at_least.format(next_xid)), (
        "slot xmin advances again after the pinned transaction commits"
    )

    node_B.sql_oneshot(f"DROP SUBSCRIPTION {subname_BA2}", dbname="dbb")
    node_B.sql("DROP DATABASE dbb")

    # --- pg_conflict_detection slot dropped with the last subscription -------
    node_B.sql(f"DROP SUBSCRIPTION {subname_BA}")
    assert node_B.poll_query_until(
        "SELECT count(*) = 0 FROM pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), "the slot 'pg_conflict_detection' has been dropped on Node B"

    node_A.sql(f"DROP SUBSCRIPTION {subname_AB}")
    assert node_A.poll_query_until(
        "SELECT count(*) = 0 FROM pg_replication_slots "
        "WHERE slot_name = 'pg_conflict_detection'"
    ), "the slot 'pg_conflict_detection' has been dropped on Node A"

    # --- a conflict log table is system-managed: ALTER TABLE SET TABLESPACE --
    # must be rejected directly on it.
    with pytest.raises(
        LibpqError, match=rf'cannot alter conflict log table "pg_conflict_log_{subid}"'
    ):
        subscriber.sql(f"ALTER TABLE {clt} SET TABLESPACE pg_default")

    # --- ALTER TABLE ALL IN TABLESPACE must skip conflict log tables, the ----
    # same way it skips catalog and TOAST tables, instead of failing. Use an
    # isolated database so the bulk move only touches the objects created
    # here.
    subscriber.sql("CREATE DATABASE clt_ts_test")
    # The whole scenario runs inside that database; the drops at the end must
    # not, so the default is cleared again before them.
    subscriber.default_connection_options = {"dbname": "clt_ts_test"}
    with pytest.warns(
        PostgresWarning, match="subscription was created, but is not connected"
    ):
        subscriber.sql(
            "CREATE SUBSCRIPTION sub_ts_test "
            "CONNECTION 'dbname=nonexistent' PUBLICATION pub "
            "WITH (connect=false, conflict_log_destination='table')"
        )

    # A plain user table that should be moved, alongside the CLT that must not
    # be.
    subscriber.sql("CREATE TABLE user_tbl (i int)")

    # Outside the data directory, which would only get a WARNING.
    ts_dir = subscriber.basedir / "backup_space"
    ts_dir.mkdir()
    subscriber.sql(f"CREATE TABLESPACE backup_space LOCATION '{ts_dir}'")

    # The bulk move succeeds: the user table is relocated while the CLT is
    # skipped.
    subscriber.sql(
        "ALTER TABLE ALL IN TABLESPACE pg_default SET TABLESPACE backup_space"
    )

    assert (
        subscriber.sql(
            "SELECT reltablespace <> 0 FROM pg_class WHERE relname = 'user_tbl'"
        )
        is True
    ), "ALTER TABLE ALL IN TABLESPACE moves an ordinary user table"

    assert (
        subscriber.sql(
            "SELECT count(*) FROM pg_class c JOIN pg_subscription s "
            "ON c.relname = 'pg_conflict_log_' || s.oid "
            "WHERE s.subname = 'sub_ts_test' AND c.reltablespace <> 0"
        )
        == 0
    ), "ALTER TABLE ALL IN TABLESPACE skips the conflict log table"

    # Cleanup. The subscription has no real publisher connection, so detach
    # its slot before dropping it.
    subscriber.sql_batch(
        "ALTER SUBSCRIPTION sub_ts_test DISABLE",
        "ALTER SUBSCRIPTION sub_ts_test SET (slot_name = NONE)",
        "DROP SUBSCRIPTION sub_ts_test",
    )
    subscriber.default_connection_options = {}
    subscriber.sql("DROP DATABASE clt_ts_test")
    subscriber.sql("DROP TABLESPACE backup_space")

    # --- the conflict log table vs. prepared transactions ---------------------
    # ALTER SUBSCRIPTION ... SET (conflict_log_destination = 'log') drops the
    # conflict log table, so it's only allowed on a disabled subscription
    # without prepared transactions. Dropping the subscription or changing its
    # owner is refused while prepared transactions exist too.
    publisher.sql_batch(
        "CREATE TABLE tab_2pc (a int PRIMARY KEY)",
        "CREATE PUBLICATION pub_2pc FOR TABLE tab_2pc",
    )
    subscriber.sql("CREATE TABLE tab_2pc (a int PRIMARY KEY)")
    subscriber.sql(
        "CREATE SUBSCRIPTION sub_2pc "
        f"CONNECTION '{connstr} application_name=sub_2pc' PUBLICATION pub_2pc "
        "WITH (two_phase = true, conflict_log_destination = 'table')"
    )
    subscriber.wait_for_subscription_sync(publisher, "sub_2pc")
    subscriber.poll_query_until(
        "SELECT subtwophasestate = 'e' FROM pg_subscription WHERE subname = 'sub_2pc'"
    )
    clt_2pc = subscriber.sql(
        "SELECT subconflictlogrelid::regclass FROM pg_subscription "
        "WHERE subname = 'sub_2pc'"
    )

    # Remove a replicated row locally, so that the remote DELETE of it raises a
    # delete_missing conflict inside the prepared transaction.
    publisher.sql("INSERT INTO tab_2pc VALUES (1)")
    publisher.wait_for_catchup("sub_2pc")
    subscriber.sql("DELETE FROM tab_2pc")
    publisher.sql_batch(
        "BEGIN", "DELETE FROM tab_2pc WHERE a = 1", "PREPARE TRANSACTION 'gx_2pc'"
    )
    publisher.wait_for_catchup("sub_2pc")

    # The prepared transaction holds the lock taken to record the conflict.
    assert (
        subscriber.sql(
            f"SELECT count(*) FROM pg_locks WHERE relation = '{clt_2pc}'::regclass "
            "AND pid IS NULL AND granted"
        )
        == 1
    ), "prepared transaction holds a lock on the conflict log table"

    with pytest.raises(
        LibpqError,
        match='cannot set option "conflict_log_destination" for enabled subscription',
    ):
        subscriber.sql("ALTER SUBSCRIPTION sub_2pc SET (conflict_log_destination = 'log')")

    subscriber.sql_batch(
        "CREATE ROLE regress_2pc_owner",
        "GRANT CREATE ON DATABASE postgres TO regress_2pc_owner",
    )

    # The apply worker is stopped before the check, and restarted by the
    # launcher.
    offset = subscriber.current_log_position()
    with pytest.raises(
        LibpqError,
        match='cannot change owner of subscription "sub_2pc" when prepared '
        "transactions exist",
    ):
        subscriber.sql("ALTER SUBSCRIPTION sub_2pc OWNER TO regress_2pc_owner")
    subscriber.wait_for_log(
        r"FATAL: ( [A-Z0-9]+:)? terminating logical replication worker due to "
        r"administrator command",
        offset,
    )
    subscriber.wait_for_log(
        r'LOG: ( [A-Z0-9]+:)? logical replication apply worker for subscription "sub_2pc" '
        r"has started",
        offset,
    )

    stopped_2pc_worker = (
        "SELECT count(*) = 0 FROM pg_stat_subscription "
        "WHERE subname = 'sub_2pc' AND pid IS NOT NULL"
    )
    subscriber.sql("ALTER SUBSCRIPTION sub_2pc DISABLE")
    subscriber.poll_query_until(stopped_2pc_worker)

    with pytest.raises(
        LibpqError,
        match='cannot alter option "conflict_log_destination" when prepared '
        "transactions exist",
    ):
        subscriber.sql("ALTER SUBSCRIPTION sub_2pc SET (conflict_log_destination = 'log')")
    with pytest.raises(
        LibpqError,
        match='cannot drop subscription "sub_2pc" when prepared transactions exist',
    ):
        subscriber.sql("DROP SUBSCRIPTION sub_2pc")

    # Let the apply worker apply COMMIT PREPARED.
    publisher.sql("COMMIT PREPARED 'gx_2pc'")
    subscriber.sql("ALTER SUBSCRIPTION sub_2pc ENABLE")
    subscriber.poll_query_until("SELECT count(*) = 0 FROM pg_prepared_xacts")
    assert (
        subscriber.sql(
            f"SELECT count(*) FROM {clt_2pc} WHERE conflict_type = 'delete_missing'"
        )
        == 1
    ), "conflict recorded by the prepared transaction is committed"

    # Disabled and without prepared transactions, both now succeed.
    subscriber.sql("ALTER SUBSCRIPTION sub_2pc DISABLE")
    subscriber.poll_query_until(stopped_2pc_worker)
    subscriber.sql_batch(
        "ALTER SUBSCRIPTION sub_2pc OWNER TO regress_2pc_owner",
        "ALTER SUBSCRIPTION sub_2pc OWNER TO CURRENT_USER",
    )
    subscriber.sql("ALTER SUBSCRIPTION sub_2pc SET (conflict_log_destination = 'log')")
    assert (
        subscriber.sql(
            "SELECT subconflictlogrelid FROM pg_subscription WHERE subname = 'sub_2pc'"
        )
        == "0"
    ), "conflict_log_destination is changed to 'log' for disabled subscription"

    subscriber.sql("DROP SUBSCRIPTION sub_2pc")
    subscriber.sql_batch(
        "REVOKE CREATE ON DATABASE postgres FROM regress_2pc_owner",
        "DROP ROLE regress_2pc_owner",
        "DROP TABLE tab_2pc",
    )
    publisher.sql_batch("DROP PUBLICATION pub_2pc", "DROP TABLE tab_2pc")
