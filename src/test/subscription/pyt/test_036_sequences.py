# Copyright (c) 2025-2026, PostgreSQL Global Development Group

"""Port of src/test/subscription/t/036_sequences.pl.

Tests that sequences are synced to the subscriber: initial sync via FOR ALL
SEQUENCES, that REFRESH PUBLICATION syncs only newly added sequences while
REFRESH SEQUENCES re-syncs all existing ones, that copy_data=false skips value
sync, that a sequence dropped concurrently during a sequencesync batch query is
reported as missing, and that mismatched/missing/insufficiently-privileged
sequences only warn and let replication continue.
"""

QUOTE = '"regress\'quote"'  # a sequence named regress'quote
SYNCED = "SELECT count(1) = 0 FROM pg_subscription_rel WHERE srsubstate NOT IN ('r')"


def test_sequences(create_pg):
    publisher = create_pg("publisher", allows_streaming="logical")
    subscriber = create_pg("subscriber")
    connstr = publisher.connstr()

    publisher.sql_batch(
        "CREATE TABLE regress_seq_test (v BIGINT)",
        "CREATE SEQUENCE regress_s1",
        f"CREATE SEQUENCE {QUOTE}",
    )
    # The subscriber also has sequences we'll add to the publisher later.
    subscriber.sql_batch(
        "CREATE TABLE regress_seq_test (v BIGINT)",
        "CREATE SEQUENCE regress_s1",
        "CREATE SEQUENCE regress_s2",
        "CREATE SEQUENCE regress_s3",
        f"CREATE SEQUENCE {QUOTE}",
    )
    publisher.sql_batch(
        "INSERT INTO regress_seq_test SELECT nextval('regress_s1') FROM generate_series(1,100)",
        "INSERT INTO regress_seq_test SELECT nextval('\"regress''quote\"') FROM generate_series(1,100)",
    )

    publisher.sql("CREATE PUBLICATION regress_seq_pub FOR ALL SEQUENCES")
    subscriber.sql(
        f"CREATE SUBSCRIPTION regress_seq_sub CONNECTION '{connstr}' "
        "PUBLICATION regress_seq_pub"
    )
    subscriber.poll_query_until(SYNCED)

    assert subscriber.sql("SELECT last_value, is_called FROM regress_s1") == (
        100,
        True,
    ), "initial test data replicated"
    assert subscriber.sql(f"SELECT last_value, is_called FROM {QUOTE}") == (
        100,
        True,
    ), "initial test data replicated for sequence name having quotes"

    # REFRESH PUBLICATION syncs new sequences but not existing ones.
    publisher.sql_batch(
        "CREATE SEQUENCE regress_s2",
        "INSERT INTO regress_seq_test SELECT nextval('regress_s2') FROM generate_series(1,100)",
        "INSERT INTO regress_seq_test SELECT nextval('regress_s1') FROM generate_series(1,100)",
    )
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH PUBLICATION")
    subscriber.poll_query_until(SYNCED)
    assert publisher.sql("SELECT last_value, is_called FROM regress_s1") == (
        200,
        True,
    ), "Check sequence value in the publisher"
    assert subscriber.sql("SELECT last_value, is_called FROM regress_s1") == (
        100,
        True,
    ), "REFRESH PUBLICATION will not sync existing sequence"
    assert subscriber.sql("SELECT last_value, is_called FROM regress_s2") == (
        100,
        True,
    ), "REFRESH PUBLICATION will sync newly published sequence"

    # REFRESH SEQUENCES re-syncs all existing sequences but not new ones.
    publisher.sql_batch(
        "CREATE SEQUENCE regress_s3",
        "INSERT INTO regress_seq_test SELECT nextval('regress_s3') FROM generate_series(1,100)",
        "INSERT INTO regress_seq_test SELECT nextval('regress_s2') FROM generate_series(1,100)",
    )
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH SEQUENCES")
    subscriber.poll_query_until(SYNCED)
    assert subscriber.sql("SELECT last_value, is_called FROM regress_s1") == (
        200,
        True,
    ), "REFRESH SEQUENCES will sync existing sequences"
    assert subscriber.sql("SELECT last_value, is_called FROM regress_s2") == (
        200,
        True,
    ), "REFRESH SEQUENCES will sync existing sequences"
    assert subscriber.sql("SELECT last_value, is_called FROM regress_s3") == (
        1,
        False,
    ), "REFRESH SEQUENCES will not sync newly published sequence"

    subscriber.sql(
        "ALTER SUBSCRIPTION regress_seq_sub REFRESH PUBLICATION WITH (copy_data = false)"
    )
    subscriber.poll_query_until(SYNCED)
    assert subscriber.sql("SELECT last_value, is_called FROM regress_s3") == (
        1,
        False,
    ), "REFRESH PUBLICATION will not sync new sequence with copy_data = false"

    # REFRESH SEQUENCES must still be able to update sequence values and mark
    # the sequence ready when default_transaction_read_only is enabled on the
    # subscriber, i.e. the sequencesync worker must not inherit it.
    subscriber.append_conf(default_transaction_read_only=True)
    subscriber.reload()

    publisher.sql(
        "INSERT INTO regress_seq_test SELECT nextval('regress_s3') FROM generate_series(1,100)"
    )
    # The REFRESH itself is a write, so turn the setting off around it while the
    # worker it spawns still starts up with the setting enabled.
    subscriber.sql_batch(
        "SET default_transaction_read_only = off",
        "ALTER SUBSCRIPTION regress_seq_sub REFRESH SEQUENCES",
        "RESET default_transaction_read_only",
    )
    subscriber.poll_query_until(SYNCED)
    assert subscriber.sql("SELECT last_value, is_called FROM regress_s3") == (
        200,
        True,
    ), "REFRESH SEQUENCES updates the value with default_transaction_read_only on"
    assert (
        subscriber.sql(
            "SELECT srsubstate FROM pg_subscription_rel "
            "WHERE srrelid = 'regress_s3'::regclass"
        )
        == "r"
    ), "sequence is marked ready after REFRESH SEQUENCES with read-only default"

    subscriber.adjust_conf(default_transaction_read_only=None)
    subscriber.reload()

    # A sequence dropped concurrently on the publisher while the sequencesync
    # worker's batch query is running must be treated the same as any other
    # concurrently-dropped sequence (reported as "missing sequence on
    # publisher"). Hold an uncommitted DROP SEQUENCE: its AccessExclusiveLock
    # blocks the worker's pg_get_sequence_data() call, which waits for an
    # AccessShareLock. Commit the DROP once the worker is parked so its batch
    # query resumes against a sequence that no longer exists; the subsequent
    # has_sequence_privilege() then observes the missing sequence.
    pub_holder = publisher.connect()
    pub_holder.sql("BEGIN")
    pub_holder.sql("DROP SEQUENCE regress_s3")
    offset = subscriber.current_log_position()
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH SEQUENCES")
    publisher.poll_query_until(
        "SELECT EXISTS (SELECT 1 FROM pg_locks "
        "WHERE relation = 'regress_s3'::regclass "
        "AND mode = 'AccessShareLock' AND NOT granted)"
    )
    pub_holder.sql("COMMIT")
    subscriber.wait_for_log(
        r'WARNING: ( [A-Z0-9]+:)? missing sequence on publisher \("public.regress_s3"\)',
        offset,
    )
    # Recreate the dropped sequence and let it sync so later steps see a clean
    # subscription state.
    publisher.sql("CREATE SEQUENCE regress_s3")
    subscriber.poll_query_until(SYNCED)

    # A running sequencesync worker must not apply the value it fetched before
    # a sequence was removed from the subscription and added again: the new
    # entry has to be synchronized with the publisher's value.
    publisher.sql_batch(
        "CREATE SEQUENCE regress_s5",
        "SELECT setval('regress_s5', 100)",
    )
    subscriber.sql("CREATE SEQUENCE regress_s5")

    # Hold the sequence on the subscriber. The sequencesync worker waits for a
    # RowExclusiveLock on it after it has fetched the value from the publisher.
    # ALTER SEQUENCE takes ShareRowExclusiveLock, which conflicts with that but
    # not with the AccessShareLock taken by ALTER SUBSCRIPTION.
    sub_holder = subscriber.connect()
    sub_holder.sql_batch("BEGIN", "ALTER SEQUENCE regress_s5 RESTART")

    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH PUBLICATION")

    seqsync_waiting = (
        "SELECT count(*) = 1 "
        "FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
        "WHERE NOT l.granted AND l.mode = 'RowExclusiveLock' "
        "AND l.relation = 'regress_s5'::regclass "
        "AND a.backend_type = 'logical replication sequencesync worker'"
    )
    subscriber.poll_query_until(seqsync_waiting)

    # Remove the sequence from the subscription, advance it on the publisher,
    # and add it again. The removal stops the sequencesync worker, which has
    # fetched the old value.
    publisher.sql("DROP SEQUENCE regress_s5")
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH PUBLICATION")
    assert (
        subscriber.sql(
            "SELECT count(*) FROM pg_subscription_rel "
            "WHERE srrelid = 'regress_s5'::regclass"
        )
        == 0
    ), "sequence is removed from the subscription"

    publisher.sql_batch(
        "CREATE SEQUENCE regress_s5",
        "SELECT setval('regress_s5', 500)",
    )
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH PUBLICATION")
    assert (
        subscriber.sql(
            "SELECT srsubstate FROM pg_subscription_rel "
            "WHERE srrelid = 'regress_s5'::regclass"
        )
        == "i"
    ), "sequence is added again in the INIT state"

    # A new sequencesync worker, started for the sequence that was added again,
    # is now waiting for the lock. The one that had fetched the old value was
    # stopped when the sequence was removed.
    subscriber.poll_query_until(seqsync_waiting)

    sub_holder.sql("COMMIT")
    sub_holder.close()

    subscriber.poll_query_until(SYNCED)
    assert subscriber.sql("SELECT last_value, is_called FROM regress_s5") == (
        500,
        True,
    ), "sequence added again gets the current publisher value"

    # Remove the sequence again, so that it does not take part in the tests
    # below.
    publisher.sql("DROP SEQUENCE regress_s5")
    subscriber.sql("DROP SEQUENCE regress_s5")

    # Mismatched and missing sequences only warn.
    publisher.sql("CREATE SEQUENCE regress_s4 START 1 INCREMENT 2")
    subscriber.sql("CREATE SEQUENCE regress_s4 START 10 INCREMENT 2")
    offset = subscriber.current_log_position()
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH PUBLICATION")
    subscriber.wait_for_log(
        r"WARNING: ( [A-Z0-9]+:)? mismatched or renamed sequence on subscriber "
        r'\("public.regress_s4"\)',
        offset,
    )
    publisher.sql("DROP SEQUENCE regress_s4")
    subscriber.wait_for_log(
        r'WARNING: ( [A-Z0-9]+:)? missing sequence on publisher \("public.regress_s4"\)',
        offset,
    )
    # Recreate so later steps don't keep reporting the missing sequence.
    publisher.sql("CREATE SEQUENCE regress_s4 START 10 INCREMENT 2")

    # Insufficient privileges on a publisher sequence are reported as a
    # permission issue, not as a missing sequence, and replication retries.
    publisher.sql_batch(
        "CREATE ROLE regress_seq_repl LOGIN REPLICATION",
        "GRANT USAGE ON SCHEMA public TO regress_seq_repl",
        "GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO regress_seq_repl",
        "REVOKE ALL ON SEQUENCE regress_s2 FROM regress_seq_repl",
    )
    limited = connstr + " user=regress_seq_repl"
    offset = subscriber.current_log_position()
    subscriber.sql(f"ALTER SUBSCRIPTION regress_seq_sub CONNECTION '{limited}'")
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH SEQUENCES")
    subscriber.wait_for_log(
        r"WARNING: ( [A-Z0-9]+:)? insufficient privileges on publisher sequence "
        r'\("public.regress_s2"\)',
        offset,
    )

    # A sequence actually removed on the publisher is still reported as missing.
    publisher.sql("DROP SEQUENCE regress_s2")
    offset = subscriber.current_log_position()
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH SEQUENCES")
    subscriber.wait_for_log(
        r'WARNING: ( [A-Z0-9]+:)? missing sequence on publisher \("public.regress_s2"\)',
        offset,
    )

    # Remove the dropped sequence from the subscription so that the apply
    # worker does not keep starting the sequencesync worker for it, which would
    # pollute the logs and delay the next worker launch.
    subscriber.sql(
        "ALTER SUBSCRIPTION regress_seq_sub REFRESH PUBLICATION WITH (copy_data = false)"
    )

    # An error raised while synchronizing a sequence includes the sequence name
    # in the error context. Disable the subscription and wait for its workers
    # to stop before changing its connection and owner.
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub DISABLE")
    subscriber.poll_query_until(
        "SELECT count(1) = 0 FROM pg_stat_subscription "
        "WHERE subname = 'regress_seq_sub' AND pid IS NOT NULL"
    )

    # regress_s4 is owned by a role the new subscription owner cannot SET ROLE
    # to, so with run_as_owner = false (the default) synchronizing it fails
    # when switching to its owner.
    subscriber.sql_batch(
        f"ALTER SUBSCRIPTION regress_seq_sub CONNECTION '{connstr}'",
        "ALTER SUBSCRIPTION regress_seq_sub SET (password_required = false)",
        "CREATE ROLE regress_seq_sub_owner LOGIN",
        "CREATE ROLE regress_seq_other",
        "ALTER SEQUENCE regress_s1 OWNER TO regress_seq_sub_owner",
        "ALTER SEQUENCE regress_s3 OWNER TO regress_seq_sub_owner",
        f"ALTER SEQUENCE {QUOTE} OWNER TO regress_seq_sub_owner",
        "ALTER SEQUENCE regress_s4 OWNER TO regress_seq_other",
        "ALTER SUBSCRIPTION regress_seq_sub OWNER TO regress_seq_sub_owner",
        "ALTER SUBSCRIPTION regress_seq_sub ENABLE",
    )

    offset = subscriber.current_log_position()
    subscriber.sql("ALTER SUBSCRIPTION regress_seq_sub REFRESH SEQUENCES")
    subscriber.wait_for_log(
        r'ERROR: ( [A-Z0-9]+:)? role "regress_seq_sub_owner" cannot SET ROLE to '
        r'"regress_seq_other"\n.*CONTEXT:  synchronizing sequence '
        r'"public\.regress_s4" for subscription "regress_seq_sub"',
        offset,
    )
