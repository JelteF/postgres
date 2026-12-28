# Copyright (c) 2021-2026, PostgreSQL Global Development Group

"""Port of src/test/recovery/t/016_min_consistency.pl.

Checks that the minimum recovery LSN in the control file is updated by all
processes that flush pages during recovery, not just the startup process. With
tiny shared_buffers the standby's checkpointer is forced to flush pages and
update minRecoveryPoint; after a clean standby shutdown (and a violent primary
shutdown so no shutdown checkpoint is received), minRecoveryPoint on disk must
not be older than the largest page LSN of the relation. The same must hold
for a crashed primary restarted as a standby, whose minRecoveryPoint has to
keep moving after crash recovery switches to archive recovery.
"""

import pathlib
import re
import struct

from pgpyt.bins import pg_controldata


def find_largest_lsn(blocksize, filename):
    """Return the largest page LSN ("hi/lo") across all blocks of a relation
    file. The page LSN is the first 8 bytes of each block: two little-endian
    uint32s (xlogid, xrecoff)."""
    max_hi, max_lo = 0, 0
    with open(filename, "rb") as f:
        while block := f.read(blocksize):
            assert len(block) == blocksize, f"short read from {filename}"
            hi, lo = struct.unpack("<II", block[:8])
            if (hi, lo) > (max_hi, max_lo):
                max_hi, max_lo = hi, lo
    return (max_hi, max_lo)


def check_offline_consistency(node, relpath, blocksize, test_name):
    """Compare the on-disk relation blocks of a stopped node with the
    minRecoveryPoint in its control file."""
    offline_max_lsn = find_largest_lsn(blocksize, pathlib.Path(node.datadir) / relpath)

    control = pg_controldata.capture(node.datadir)
    match = re.search(r"^Minimum recovery ending location:\s*(\S+)$", control, re.M)
    assert match, "No minRecoveryPoint in control file found"
    hi, lo = match.group(1).split("/")
    offline_recovery_lsn = (int(hi, 16), int(lo, 16))

    # minRecoveryPoint must never be older than the largest LSN of the pages
    # on disk.
    assert offline_recovery_lsn >= offline_max_lsn, test_name


def test_min_consistency(create_pg):
    # Tiny shared_buffers forces the standby to discard/flush buffers so a
    # process other than startup updates minRecoveryPoint; autovacuum off so
    # only the checkpointer flushes pages.
    # Small WAL segments make crash recovery request restartpoints sooner and
    # more often, which the last part of this test needs.
    primary = create_pg(
        "primary",
        allows_streaming=True,
        initdb_opts=["--wal-segsize=1"],
        conf={"shared_buffers": "128kB", "autovacuum": False},
    )
    backup = primary.backup("bkp")
    standby = create_pg("standby", from_backup=backup, streaming_primary=primary)

    primary.sql("CREATE TABLE test1 (a int) WITH (fillfactor = 10)")
    primary.sql("INSERT INTO test1 SELECT generate_series(1, 10000)")

    # A checkpoint plus an update forces post-checkpoint full-page writes, so
    # the startup process replays those pages and advances minRecoveryPoint.
    primary.sql("CHECKPOINT")
    primary.sql("UPDATE test1 SET a = a + 1")
    primary.wait_for_catchup(standby)

    # Fill the standby's shared buffers with that data.
    standby.sql("SELECT count(*) FROM test1")

    # A second update generates no full-page writes, so the startup process
    # replays the records without flushing those pages.
    primary.sql("UPDATE test1 SET a = a + 1")

    blocksize = primary.sql(
        "SELECT setting::int FROM pg_settings WHERE name = 'block_size'"
    )
    relfilenode = primary.sql("SELECT pg_relation_filepath('test1'::regclass)")

    primary.wait_for_catchup(standby)

    # A restart point on the standby makes the checkpointer update
    # minRecoveryPoint.
    standby.sql("CHECKPOINT")

    # Violently stop the primary so the standby gets no shutdown checkpoint,
    # then cleanly stop the standby so its checkpointer writes the restart
    # point's minRecoveryPoint.
    primary.stop("immediate")
    standby.stop("fast")

    check_offline_consistency(
        standby,
        relfilenode,
        blocksize,
        "Check offline that table data is consistent with minRecoveryPoint",
    )

    # Now restart the crashed primary as a standby. It does crash recovery
    # first, then switches to archive recovery, where minRecoveryPoint has to
    # keep moving. Generate enough WAL that crash recovery requests
    # restartpoints, one for each new segment. The checkpointer has to handle
    # one of them before the switch to archive recovery for the test to detect
    # what we want. That is not guaranteed, but small WAL segments combined
    # with a larger table improve the odds.
    primary.start()
    standby.start()
    primary.sql("CHECKPOINT")
    primary.sql(
        "CREATE TABLE big AS SELECT repeat('x', 200) FROM generate_series(1, 20000)"
    )
    primary.wait_for_catchup(standby)
    primary.stop("immediate")
    standby.promote()

    # shared_buffers is large enough that the startup process does not write
    # out pages itself.
    primary.append_conf(
        shared_buffers="128MB",
        min_wal_size="2MB",
        max_wal_size="2MB",
        log_min_messages="debug2",
    )
    primary.enable_streaming(standby)
    log_offset = primary.current_log_position()
    primary.start()

    # Only informational: whether the run exercised the interesting case.
    log = primary.log_since(log_offset)
    skip_pos = log.find("skipping restartpoint, already performed")
    switch_pos = log.find("reached end of WAL in pg_wal, entering archive recovery")
    if 0 <= skip_pos < switch_pos:
        print("restartpoint handled during crash recovery")
    else:
        print("no restartpoint handled during crash recovery")

    # This page is written out by the next restartpoint.
    standby.sql("CREATE TABLE test2 (a int)")
    relfilenode2 = standby.sql("SELECT pg_relation_filepath('test2'::regclass)")
    standby.sql("CHECKPOINT")
    standby.sql("INSERT INTO test2 VALUES (1)")
    standby.wait_for_catchup(primary)
    primary.sql("CHECKPOINT")
    standby.stop("immediate")
    primary.stop("fast")

    check_offline_consistency(
        primary,
        relfilenode2,
        blocksize,
        "Check offline that table data is consistent with minRecoveryPoint "
        "after crash recovery",
    )
