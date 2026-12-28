# Copyright (c) 2025-2026, PostgreSQL Global Development Group

"""Port of src/test/recovery/t/051_effective_wal_level.pl.

Tests that effective_wal_level tracks logical replication slot creation and
deletion independently of the configured wal_level: it rises to 'logical' when
the first logical slot is created (even at wal_level='replica'), persists
across restarts and on standbys/cascades following the primary's value, falls
back to 'replica' when the last valid logical slot is gone or invalidated, and
that the activation can be safely aborted, also while a concurrent activation
is in progress.
"""

import subprocess

import pytest

from pgpyt.libpq import LibpqError


def _injection_points_available(node):
    return node.sql(
        "SELECT count(*) > 0 FROM pg_available_extensions WHERE name = 'injection_points'"
    )


def test_effective_wal_level(create_pg):
    def wal_level(node):
        # A fresh connection on purpose: effective_wal_level is reported from
        # XLogLogicalInfo, a process-local cache that a backend refreshes at
        # startup and then only when it absorbs the logical-decoding procsignal
        # barrier. A long-lived connection can therefore still report the old
        # value for a moment after the change is visible system-wide, which is
        # exactly the window the waits below leave open.
        return node.sql_oneshot(
            "SELECT current_setting('wal_level'), current_setting('effective_wal_level')"
        )

    def wait_logical_disabled(node):
        node.poll_query_until(
            "SELECT current_setting('effective_wal_level') = 'replica'"
        )

    def connect_with_pid(node):
        conn = node.connect()
        return conn, conn.sql("SELECT pg_backend_pid()")

    def close_and_wait(node, conn, pid):
        # A session's local injection points are only detached once its
        # backend finishes exit processing, which happens asynchronously after
        # the disconnect. Wait for that so the same point names can be reused.
        conn.close()
        node.poll_query_until(
            "SELECT count(*) = 0 FROM pg_stat_activity WHERE pid = $1", pid
        )

    primary = create_pg(
        "primary", allows_streaming=True, conf={"log_min_messages": "debug1"}
    )

    assert wal_level(primary) == ("replica", "replica"), (
        "wal_level and effective_wal_level start as 'replica'"
    )

    # A physical slot doesn't affect effective_wal_level.
    primary.sql(
        "SELECT pg_create_physical_replication_slot('test_phy_slot', false, false)"
    )
    assert wal_level(primary) == ("replica", "replica"), (
        "effective_wal_level doesn't change with a new physical slot"
    )
    primary.sql("SELECT pg_drop_replication_slot('test_phy_slot')")

    # A temporary logical slot enables logical decoding then, on session end,
    # delegates disabling it to the checkpointer.
    enable_msg = (
        "logical decoding is enabled upon creating a new logical replication slot"
    )
    offset = primary.current_log_position()
    # A temp slot is dropped when its session ends, which is what hands off
    # disabling logical decoding to the checkpointer; use a one-shot
    # connection so that happens right after this statement instead of only
    # when the cached default connection eventually closes.
    primary.sql_oneshot(
        "SELECT pg_create_logical_replication_slot('test_tmp_slot', 'test_decoding', true)"
    )
    assert enable_msg in primary.log_since(offset), (
        "logical decoding enabled upon creating a temp slot"
    )
    wait_logical_disabled(primary)

    # Logical decoding is also disabled again after a REPACK that used it.
    primary.sql("CREATE TABLE foo(a int primary key)")
    offset = primary.current_log_position()
    primary.sql("REPACK (concurrently) foo")
    assert enable_msg in primary.log_since(offset), "logical decoding enabled by repack"
    wait_logical_disabled(primary)
    assert wal_level(primary) == ("replica", "replica"), (
        "logical decoding disabled after repack"
    )

    # A backend must apply an XLogLogicalInfo update that it received while
    # its transaction block was in the failed state once the block ends. The
    # failed transaction keeps its XID until ROLLBACK, so the update is
    # deferred; it must not be carried over into the next transaction.
    with primary.connect() as aborted:
        aborted.sql("BEGIN")
        aborted.sql("SELECT pg_current_xact_id()")
        with pytest.raises(LibpqError, match="division by zero"):
            aborted.sql("SELECT 1/0")

        # Enable logical decoding while the backend is idle in the failed
        # transaction block. This waits for all backends to absorb the barrier.
        primary.sql(
            "SELECT pg_create_logical_replication_slot('test_aborted_slot', "
            "'test_decoding')"
        )

        aborted.sql("ROLLBACK")
        level = aborted.sql("SELECT current_setting('effective_wal_level')")
        assert level == "logical", (
            "effective_wal_level is updated after rolling back a failed transaction block"
        )

    primary.sql("SELECT pg_drop_replication_slot('test_aborted_slot')")
    wait_logical_disabled(primary)

    # A persistent logical slot raises effective_wal_level to 'logical'.
    primary.sql("SELECT pg_create_logical_replication_slot('test_slot', 'pgoutput')")
    assert wal_level(primary) == ("replica", "logical"), (
        "effective_wal_level increased to 'logical' upon a logical slot creation"
    )

    # It persists across a restart.
    primary.pg_ctl("restart")
    assert wal_level(primary) == ("replica", "logical"), (
        "effective_wal_level remains 'logical' after a server restart"
    )

    # Creating and dropping another slot leaves it 'logical' (one slot remains).
    primary.sql("SELECT pg_create_logical_replication_slot('test_slot2', 'pgoutput')")
    primary.sql("SELECT pg_drop_replication_slot('test_slot2')")
    assert wal_level(primary) == ("replica", "logical"), (
        "effective_wal_level stays 'logical' as one slot remains"
    )

    # The server can't start with wal_level='minimal' while a slot exists.
    primary.adjust_conf(wal_level="minimal")
    primary.adjust_conf(max_wal_senders="0")
    primary.stop()
    offset = primary.current_log_position()
    with pytest.raises(subprocess.CalledProcessError):
        primary.start()
    assert (
        'logical replication slot "test_slot" exists, but "wal_level" < "replica"'
        in primary.log_since(offset)
    ), "logical slots require logical decoding enabled at server startup"

    # Revert, and add settings to test disabling logical decoding when the last
    # logical slot is invalidated.
    primary.adjust_conf(wal_level="replica")
    primary.adjust_conf(max_wal_senders="10")
    primary.append_conf(
        min_wal_size="32MB", max_wal_size="32MB", max_slot_wal_keep_size="16MB"
    )
    primary.start()

    # Advance WAL so the slot gets invalidated.
    primary.advance_wal(2)
    primary.sql("CHECKPOINT")
    assert (
        primary.sql(
            "SELECT invalidation_reason = 'wal_removed' FROM pg_replication_slots "
            "WHERE slot_name = 'test_slot'"
        )
        is True
    ), "test_slot gets invalidated due to wal_removed"

    wait_logical_disabled(primary)
    assert wal_level(primary) == ("replica", "replica"), (
        "effective_wal_level decreased to 'replica' after invalidating the last slot"
    )

    # Revert the WAL-size settings and restart.
    primary.adjust_conf(max_slot_wal_keep_size=None)
    primary.adjust_conf(min_wal_size=None)
    primary.adjust_conf(max_wal_size=None)
    primary.pg_ctl("restart")

    # Recreate the logical slot to enable logical decoding again.
    primary.sql("SELECT pg_drop_replication_slot('test_slot')")
    primary.sql("SELECT pg_create_logical_replication_slot('test_slot', 'pgoutput')")

    # Take a backup while effective_wal_level is 'logical' (slots are excluded).
    backup = primary.backup("my_backup")

    standby1 = create_pg("standby1", from_backup=backup, streaming_primary=primary)

    # Creating a logical slot on the standby succeeds as the primary enables it.
    primary.wait_for_catchup(standby1)
    standby1.create_logical_slot_on_standby(primary, "standby1_slot", "postgres")

    # Promoting standby1 (which has a logical slot) keeps it 'logical'.
    standby1.promote()
    assert wal_level(standby1) == ("replica", "logical"), (
        "effective_wal_level remains 'logical' after the promotion"
    )
    # And a logical slot can be created after the promotion.
    standby1.sql(
        "SELECT pg_create_logical_replication_slot('standby1_slot2', 'pgoutput')"
    )
    standby1.stop()

    # standby2 starts with wal_level='logical'.
    standby2 = create_pg(
        "standby2",
        from_backup=backup,
        streaming_primary=primary,
        start=False,
        conf={"wal_level": "logical"},
    )
    standby2.start()
    backup3 = standby2.backup("my_backup3")

    # A cascaded standby starting with wal_level='replica'.
    cascade = create_pg(
        "cascade",
        from_backup=backup3,
        streaming_primary=standby2,
        start=False,
    )
    cascade.adjust_conf(wal_level="replica")
    cascade.start()

    # effective_wal_level on the standby and cascade follow the primary.
    assert wal_level(standby2) == ("logical", "logical"), "wal levels on standby"
    assert wal_level(cascade) == ("replica", "logical"), (
        "wal levels on cascaded standby"
    )

    # Dropping the primary's last logical slot decreases effective_wal_level
    # everywhere.
    primary.sql("SELECT pg_drop_replication_slot('test_slot')")
    wait_logical_disabled(primary)
    lsn = primary.lsn("flush")
    primary.wait_for_catchup(standby2, "replay", lsn)
    standby2.wait_for_catchup(cascade, "replay", lsn)

    assert wal_level(primary) == ("replica", "replica"), (
        "decreased to 'replica' on primary"
    )
    assert wal_level(standby2) == ("logical", "replica"), (
        "decreased to 'replica' on standby"
    )
    assert wal_level(cascade) == ("replica", "replica"), (
        "decreased to 'replica' on cascade"
    )

    # Promoting standby2 (wal_level=logical) raises effective_wal_level on the
    # cascade, which now follows it.
    standby2.promote()
    standby2.wait_for_catchup(cascade)
    assert wal_level(cascade) == ("replica", "logical"), (
        "increased to 'logical' on cascade as the new primary has wal_level='logical'"
    )
    standby2.stop()
    cascade.stop()

    # standby3 streams from the primary.
    standby3 = create_pg("standby3", from_backup=backup, streaming_primary=primary)

    primary.sql("SELECT pg_create_logical_replication_slot('test_slot', 'pgoutput')")
    primary.wait_for_catchup(standby3)
    standby3.create_logical_slot_on_standby(primary, "standby3_slot", "postgres")

    # Dropping the primary's slot decreases effective_wal_level there, which
    # invalidates the standby's slot for 'wal_level_insufficient'.
    primary.sql("SELECT pg_drop_replication_slot('test_slot')")
    wait_logical_disabled(primary)
    assert wal_level(primary) == ("replica", "replica"), (
        "decreased to 'replica' on the primary to invalidate standby's slots"
    )
    standby3.poll_query_until(
        "SELECT invalidation_reason = 'wal_level_insufficient' FROM pg_replication_slots "
        "WHERE slot_name = 'standby3_slot'"
    )

    # The invalidated slot is restored across a restart.
    standby3.pg_ctl("restart")
    assert wal_level(standby3) == ("replica", "replica"), (
        "decreased to 'replica' on standby"
    )

    with pytest.raises(
        LibpqError,
        match='logical decoding on standby requires "effective_wal_level" >= "logical" '
        "on the primary",
    ):
        standby3.sql("SELECT pg_logical_slot_get_changes('standby3_slot', null, null)")

    # Restart the primary with wal_level='logical' and a new slot.
    primary.append_conf(wal_level="logical")
    primary.pg_ctl("restart")
    primary.sql("SELECT pg_create_logical_replication_slot('test_slot', 'pgoutput')")
    primary.wait_for_catchup(standby3)
    assert wal_level(primary) == ("logical", "logical"), "WAL levels on the primary"
    assert wal_level(standby3) == ("replica", "logical"), (
        "increased to 'logical' again on standby"
    )

    # Setting wal_level back to 'replica' keeps effective_wal_level 'logical'
    # since a logical slot remains.
    primary.adjust_conf(wal_level="replica")
    primary.pg_ctl("restart")
    primary.wait_for_catchup(standby3)
    assert wal_level(primary) == ("replica", "logical"), (
        "remains 'logical' on primary even after setting wal_level to 'replica'"
    )
    assert wal_level(standby3) == ("replica", "logical"), (
        "remains 'logical' on standby even after wal_level set to 'replica' on primary"
    )

    # Promoting standby3 with no valid logical slot drops it to 'replica'.
    standby3.promote()
    assert wal_level(standby3) == ("replica", "replica"), (
        "decreased to 'replica' as there is no valid logical slot"
    )
    standby3.sql("SELECT pg_drop_replication_slot('standby3_slot')")
    standby3.stop()

    # The remaining tests exercise injection points; skip if unavailable.
    if not _injection_points_available(primary):
        return

    # Race between startup and the logical-decoding status change at end of
    # recovery.
    standby4 = create_pg("standby4", from_backup=backup, streaming_primary=primary)
    primary.wait_for_catchup(standby4)
    standby4.create_logical_slot_on_standby(primary, "standby4_slot", "postgres")

    primary.sql("CREATE EXTENSION injection_points")
    primary.wait_for_catchup(standby4)
    standby4.sql(
        "SELECT injection_points_attach("
        "'startup-logical-decoding-status-change-end-of-recovery', 'wait')"
    )

    # Promote without waiting, and wait for the startup process to reach the
    # injection point.
    standby4.sql("SELECT pg_promote(false)")
    standby4.wait_for_event(
        "startup", "startup-logical-decoding-status-change-end-of-recovery"
    )

    # Drop the logical slot, requesting the checkpointer disable logical decoding.
    standby4.sql("SELECT pg_drop_replication_slot('standby4_slot')")
    standby4.sql(
        "SELECT injection_points_wakeup("
        "'startup-logical-decoding-status-change-end-of-recovery')"
    )

    wait_logical_disabled(standby4)
    assert wal_level(standby4) == ("replica", "replica"), (
        "effective_wal_level properly decreased to 'replica'"
    )
    standby4.stop()

    # Test aborting the logical-decoding activation process. Drop the primary's
    # slot first to decrease its effective_wal_level to 'replica'.
    primary.sql("SELECT pg_drop_replication_slot('test_slot')")
    wait_logical_disabled(primary)
    assert wal_level(primary) == ("replica", "replica"), (
        "decreased to 'replica' on primary"
    )

    # Concurrent activations must not write redundant status-change records.
    # One session stops in the middle of the activation process.
    creating, creating_pid = connect_with_pid(primary)
    creating.sql("SELECT injection_points_set_local()")
    creating.sql(
        "SELECT injection_points_attach('logical-decoding-activation', 'wait')"
    )
    create_future = creating.background_sql(
        "SELECT pg_create_logical_replication_slot('slot_1', 'test_decoding')"
    )
    primary.wait_for_event("client backend", "logical-decoding-activation")

    # A second backend concurrently enables logical decoding and finishes
    # creating its slot, writing the status-change record. That slot reserves
    # its decoding start point after its own status-change record.
    primary.sql("SELECT pg_create_logical_replication_slot('slot_2', 'test_decoding')")
    assert wal_level(primary) == ("replica", "logical"), (
        "logical decoding enabled by the first of two concurrent activations"
    )

    # Resume the first backend to complete the slot creation. It must not write
    # a second, redundant status-change record as logical decoding is already
    # enabled.
    primary.sql("SELECT injection_points_wakeup('logical-decoding-activation')")
    create_future.result()
    close_and_wait(primary, creating, creating_pid)

    # Decode from slot_2, whose start point precedes where a redundant
    # status-change record would have been written; this fails in xlog_decode()
    # if one exists.
    assert (
        primary.sql(
            "SELECT count(*) FROM pg_logical_slot_get_changes('slot_2', NULL, NULL, "
            "'skip-empty-xacts', '1')"
        )
        == 0
    ), "decoding a concurrently-created slot succeeds"

    # Restore the disabled state for the tests that follow.
    primary.sql_batch(
        "SELECT pg_drop_replication_slot('slot_1')",
        "SELECT pg_drop_replication_slot('slot_2')",
    )
    wait_logical_disabled(primary)

    # Logging a standby snapshot during the activation must not trip the
    # assertion in LogStandbySnapshot() that fails if ProcArrayLock is released
    # too early.

    # A transaction with an XID delays its XLogLogicalInfo cache update.
    # debug_parallel_query is disabled so that pg_log_standby_snapshot() runs in
    # the leader backend, where the local injection point is attached.
    snapshot = primary.connect()
    snapshot.sql_batch(
        "SET debug_parallel_query = off",
        "SELECT injection_points_set_local()",
        "SELECT injection_points_attach('log-standby-snapshot', 'wait')",
        "BEGIN",
        "SELECT pg_current_xact_id()",
    )

    # Stop the activation right before enabling logical decoding.
    creating, creating_pid = connect_with_pid(primary)
    creating.sql("SELECT injection_points_set_local()")
    creating.sql(
        "SELECT injection_points_attach('logical-decoding-activation', 'wait')"
    )
    create_future = creating.background_sql(
        "SELECT pg_create_logical_replication_slot('slot_snapshot', 'test_decoding')"
    )
    primary.wait_for_event("client backend", "logical-decoding-activation")

    # Stop logging a standby snapshot before collecting running transactions.
    snapshot_future = snapshot.background_sql("SELECT pg_log_standby_snapshot()")
    primary.wait_for_event("client backend", "log-standby-snapshot")

    # Let the activation complete, then resume logging the snapshot.
    offset = primary.current_log_position()
    primary.sql("SELECT injection_points_wakeup('logical-decoding-activation')")
    primary.wait_for_log(enable_msg, offset)
    primary.sql("SELECT injection_points_wakeup('log-standby-snapshot')")
    snapshot_future.result()

    # The slot creation waits for the transaction to finish.
    snapshot.sql("COMMIT")
    snapshot.close()
    create_future.result()
    close_and_wait(primary, creating, creating_pid)
    assert wal_level(primary) == ("replica", "logical"), (
        "standby snapshot is logged during the activation of logical decoding"
    )

    # Restore the disabled state for the tests that follow.
    primary.sql("SELECT pg_drop_replication_slot('slot_snapshot')")
    wait_logical_disabled(primary)

    # Start creating a logical slot, which activates logical decoding but waits
    # at the injection point.
    creating, creating_pid = connect_with_pid(primary)
    creating.sql("SELECT injection_points_set_local()")
    creating.sql(
        "SELECT injection_points_attach('logical-decoding-activation', 'wait')"
    )
    create_future = creating.background_sql(
        "SELECT pg_create_logical_replication_slot('slot_canceled', 'pgoutput')"
    )
    try:
        primary.wait_for_event("client backend", "logical-decoding-activation")
        # Cancel that backend, aborting the activation.
        offset = primary.current_log_position()
        primary.sql(
            "SELECT pg_cancel_backend(pid) FROM pg_stat_activity "
            "WHERE query ~ 'slot_canceled' AND pid <> pg_backend_pid()"
        )
        primary.wait_for_log("aborting logical decoding activation process", offset)
        # The abort delegates undoing the partial activation to the
        # checkpointer, so wait for it rather than checking immediately.
        wait_logical_disabled(primary)
    finally:
        with pytest.raises(LibpqError, match="canceling statement due to user request"):
            create_future.result()
        close_and_wait(primary, creating, creating_pid)

    # Test concurrent activation processes where one is interrupted. One
    # session again stops in the middle of the activation process.
    creating, creating_pid = connect_with_pid(primary)
    creating.sql("SELECT injection_points_set_local()")
    creating.sql(
        "SELECT injection_points_attach('logical-decoding-activation', 'wait')"
    )
    create_future = creating.background_sql(
        "SELECT pg_create_logical_replication_slot('slot_canceled2', 'pgoutput')"
    )
    try:
        primary.wait_for_event("client backend", "logical-decoding-activation")

        # Another backend concurrently enables logical decoding; the stalled
        # activation must not block it.
        primary.sql(
            "SELECT pg_create_logical_replication_slot('test_slot2', 'pgoutput')"
        )
        assert wal_level(primary) == ("replica", "logical"), (
            "the concurrent activation has done properly"
        )

        # Cancel the stalled backend, aborting its activation process. This
        # must not affect the concurrently created slot.
        offset = primary.current_log_position()
        primary.sql(
            "SELECT pg_cancel_backend(pid) FROM pg_stat_activity "
            "WHERE query ~ 'slot_canceled2' AND pid <> pg_backend_pid()"
        )
        primary.wait_for_log("canceling statement due to user request", offset)
        assert wal_level(primary) == ("replica", "logical"), (
            "effective_wal_level remains 'logical' even after the concurrent "
            "activation is interrupted"
        )
    finally:
        with pytest.raises(LibpqError, match="canceling statement due to user request"):
            create_future.result()
        close_and_wait(primary, creating, creating_pid)

    # Races between the deactivation of logical decoding and slot creation
    # during recovery. Logical decoding can be deactivated while a logical slot
    # is being created on a standby, either by replaying an
    # XLOG_LOGICAL_DECODING_STATUS_CHANGE record or by the end-of-recovery
    # transition upon promotion. Slot creation paths must detect the
    # deactivation after creating their slot and fail cleanly, instead of
    # leaving behind a slot that cannot be decoded.

    # Restore the disabled state, and disable autovacuum so that the primary
    # assigns no XIDs, keeping the slot synchronization test below
    # deterministic.
    primary.sql("SELECT pg_drop_replication_slot('test_slot2')")
    wait_logical_disabled(primary)
    primary.sql_batch("ALTER SYSTEM SET autovacuum = off", "SELECT pg_reload_conf()")

    # standby5 has the requirements for slot synchronization.
    primary.sql("SELECT pg_create_physical_replication_slot('phys_slot')")
    standby5 = create_pg(
        "standby5",
        from_backup=backup,
        streaming_primary=primary,
        start=False,
        conf={"primary_slot_name": "phys_slot", "hot_standby_feedback": True},
    )
    standby5.start()

    # Slot synchronization must not persist a slot whose remote slot
    # information was fetched before a deactivation was replayed. Otherwise the
    # slot would survive with a restart_lsn preceding the deactivation, as the
    # slot invalidation performed by the replay cannot find a slot that has not
    # been created yet.

    # Enable logical decoding by creating a failover slot, and wait for the
    # standby to replay the activation.
    primary.sql(
        "SELECT pg_create_logical_replication_slot('sync_slot', 'test_decoding', "
        "false, false, true)"
    )
    primary.wait_for_catchup(standby5)
    assert wal_level(standby5) == ("replica", "logical"), (
        "logical decoding got activated on standby5"
    )

    # Start slot synchronization, stopping it after fetching the remote slot
    # information but before creating the local slot. Note that this point waits
    # when reaching the creation of slot "sync_slot".
    syncing, syncing_pid = connect_with_pid(standby5)
    syncing.sql("SELECT injection_points_set_local()")
    syncing.sql(
        "SELECT injection_points_attach('replication-slot-create-begin', 'wait', "
        "'sync_slot')"
    )
    sync_future = syncing.background_sql("SELECT pg_sync_replication_slots()")
    standby5.wait_for_event("client backend", "replication-slot-create-begin")

    # Drop the last logical slot on the primary and wait for the standby to
    # replay the deactivation.
    primary.sql("SELECT pg_drop_replication_slot('sync_slot')")
    wait_logical_disabled(primary)
    primary.wait_for_catchup(standby5)
    assert wal_level(standby5) == ("replica", "replica"), (
        "logical decoding got deactivated on standby5"
    )

    # Resume the slot synchronization; it must skip persisting the slot.
    offset = standby5.current_log_position()
    standby5.sql("SELECT injection_points_wakeup('replication-slot-create-begin')")
    standby5.wait_for_log(
        'could not synchronize replication slot "sync_slot"', offset
    )
    sync_future.result()
    close_and_wait(standby5, syncing, syncing_pid)
    assert standby5.sql("SELECT count(*) FROM pg_replication_slots") == 0, (
        "no synced slot is left behind on standby5"
    )

    # The same race, but with the slot re-created on the primary before the
    # slot synchronization resumes. Logical decoding is enabled again by the
    # time the local slot is created, so checking the logical decoding status
    # alone cannot tell that the remote slot information predates the
    # deactivation.
    primary.sql(
        "SELECT pg_create_logical_replication_slot('sync_slot', 'test_decoding', "
        "false, false, true)"
    )
    primary.wait_for_catchup(standby5)
    assert wal_level(standby5) == ("replica", "logical"), (
        "logical decoding got activated on standby5 for the re-creation test"
    )

    syncing, syncing_pid = connect_with_pid(standby5)
    syncing.sql("SELECT injection_points_set_local()")
    syncing.sql(
        "SELECT injection_points_attach('replication-slot-create-begin', 'wait', "
        "'sync_slot')"
    )
    sync_future = syncing.background_sql("SELECT pg_sync_replication_slots()")
    standby5.wait_for_event("client backend", "replication-slot-create-begin")

    # Drop and re-create the slot, and wait for the standby to replay both the
    # deactivation and the activation.
    primary.sql("SELECT pg_drop_replication_slot('sync_slot')")
    wait_logical_disabled(primary)
    primary.sql(
        "SELECT pg_create_logical_replication_slot('sync_slot', 'test_decoding', "
        "false, false, true)"
    )
    restart_lsn = primary.sql(
        "SELECT restart_lsn FROM pg_replication_slots WHERE slot_name = 'sync_slot'"
    )
    primary.wait_for_catchup(standby5)
    assert wal_level(standby5) == ("replica", "logical"), (
        "logical decoding got deactivated and activated again on standby5"
    )

    # Resume the slot synchronization. It must drop the slot created from the
    # stale information, and re-create it from the re-created remote slot on
    # retry.
    offset = standby5.current_log_position()
    standby5.sql_batch(
        "SELECT injection_points_detach('replication-slot-create-begin')",
        "SELECT injection_points_wakeup('replication-slot-create-begin')",
    )
    standby5.wait_for_log(
        r'could not synchronize replication slot "sync_slot".*\n.*DETAIL:  '
        r"Logical decoding was disabled after the remote slot's restart LSN",
        offset,
    )
    standby5.poll_query_until(
        "SELECT restart_lsn >= $1 FROM pg_replication_slots "
        "WHERE slot_name = 'sync_slot'",
        restart_lsn,
    )

    # Drop the remote slot so that the slot synchronization has nothing left to
    # retry, keeping logical decoding enabled with another slot as the slot
    # synchronization requires it.
    primary.sql_batch(
        "SELECT pg_create_logical_replication_slot('test_slot4', 'test_decoding')",
        "SELECT pg_drop_replication_slot('sync_slot')",
    )
    primary.wait_for_catchup(standby5)
    sync_future.result()
    close_and_wait(standby5, syncing, syncing_pid)

    # The slot created on retry may or may not have been persisted by the time
    # the remote slot was dropped. One more synchronization cycle drops the
    # local slot either way.
    standby5.sql("SELECT pg_sync_replication_slots()")

    primary.sql("SELECT pg_drop_replication_slot('test_slot4')")
    wait_logical_disabled(primary)
    primary.wait_for_catchup(standby5)
    assert standby5.sql("SELECT count(*) FROM pg_replication_slots") == 0, (
        "no synced slot is left behind on standby5 after the re-creation test"
    )

    # Logical slot creation on a standby must fail cleanly if logical decoding
    # is concurrently deactivated by the end-of-recovery transition upon
    # promotion.
    primary.sql(
        "SELECT pg_create_logical_replication_slot('test_slot3', 'test_decoding')"
    )
    primary.wait_for_catchup(standby5)
    assert wal_level(standby5) == ("replica", "logical"), (
        "logical decoding got activated again on standby5"
    )

    # Hold the startup process right after the end-of-recovery status change,
    # before recovery actually ends.
    standby5.sql(
        "SELECT injection_points_attach("
        "'startup-logical-decoding-status-change-end-of-recovery', 'wait')"
    )

    # Start creating a logical slot, stopping it before creating the slot. Note
    # that this point waits when reaching the creation of slot "standby5_slot".
    creating, creating_pid = connect_with_pid(standby5)
    creating.sql("SELECT injection_points_set_local()")
    creating.sql(
        "SELECT injection_points_attach('replication-slot-create-begin', 'wait', "
        "'standby5_slot')"
    )
    create_future = creating.background_sql(
        "SELECT pg_create_logical_replication_slot('standby5_slot', 'test_decoding')"
    )
    standby5.wait_for_event("client backend", "replication-slot-create-begin")

    # Promote without waiting; the startup process deactivates logical decoding
    # as there is no logical slot, and stops at the injection point, still in
    # recovery.
    standby5.sql("SELECT pg_promote(false)")
    standby5.wait_for_event(
        "startup", "startup-logical-decoding-status-change-end-of-recovery"
    )

    # Resume the slot creation; it must fail cleanly.
    standby5.sql("SELECT injection_points_wakeup('replication-slot-create-begin')")
    with pytest.raises(
        LibpqError,
        match='logical decoding on standby requires "effective_wal_level" >= '
        '"logical" on the primary',
    ):
        create_future.result()
    close_and_wait(standby5, creating, creating_pid)
    assert standby5.sql("SELECT count(*) FROM pg_replication_slots") == 0, (
        "no slot is left behind on standby5"
    )

    # Let the promotion complete.
    standby5.sql(
        "SELECT injection_points_wakeup("
        "'startup-logical-decoding-status-change-end-of-recovery')"
    )
    standby5.sql(
        "SELECT injection_points_detach("
        "'startup-logical-decoding-status-change-end-of-recovery')"
    )
    standby5.poll_query_until("SELECT NOT pg_is_in_recovery()")

    # Retrying the slot creation on the promoted standby5 must succeed and
    # activate logical decoding.
    standby5.sql(
        "SELECT pg_create_logical_replication_slot('standby5_slot', 'test_decoding')"
    )
    assert wal_level(standby5) == ("replica", "logical"), (
        "logical decoding got activated on the promoted standby5 after retry"
    )
    standby5.stop()

    # Logical slot creation during the end-of-recovery activation must not
    # reserve a restart_lsn preceding the status-change record.

    # Disable logical decoding on the primary so that standby6 starts with
    # logical decoding disabled, then activates it upon promotion due to its
    # local wal_level = 'logical'.
    primary.sql("SELECT pg_drop_replication_slot('test_slot3')")
    wait_logical_disabled(primary)

    standby6 = create_pg(
        "standby6",
        from_backup=backup,
        streaming_primary=primary,
        conf={"wal_level": "logical"},
    )
    primary.wait_for_catchup(standby6)

    # Promote standby6 without waiting and pause the startup process right
    # after it enables logical decoding and writes the status-change record,
    # while RecoveryInProgress() is still true.
    standby6.sql_batch(
        "SELECT injection_points_attach("
        "'startup-logical-decoding-status-change-end-of-recovery', 'wait')",
        "SELECT pg_promote(false)",
    )
    standby6.wait_for_event(
        "startup", "startup-logical-decoding-status-change-end-of-recovery"
    )

    # Start creating a logical slot and wait until ReplicationSlotReserveWal()
    # sets restart_lsn while the server is still in recovery.
    creating = standby6.connect()
    create_future = creating.background_sql(
        "SELECT pg_create_logical_replication_slot('standby6_slot', 'test_decoding')"
    )
    standby6.poll_query_until(
        "SELECT restart_lsn IS NOT NULL FROM pg_replication_slots "
        "WHERE slot_name = 'standby6_slot'"
    )

    # Complete promotion and log a standby snapshot so that the slot creation
    # can finish finding its decoding start point.
    standby6.sql_batch(
        "SELECT injection_points_detach("
        "'startup-logical-decoding-status-change-end-of-recovery')",
        "SELECT injection_points_wakeup("
        "'startup-logical-decoding-status-change-end-of-recovery')",
    )
    standby6.poll_query_until("SELECT NOT pg_is_in_recovery()")
    standby6.sql("SELECT pg_log_standby_snapshot()")

    # Raises if the slot creation fails during the end-of-recovery activation.
    create_future.result()
    creating.close()
    standby6.stop()
