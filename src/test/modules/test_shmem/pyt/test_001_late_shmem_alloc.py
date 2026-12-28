# Copyright (c) 2025-2026, PostgreSQL Global Development Group

"""Port of src/test/modules/test_shmem/t/001_late_shmem_alloc.pl."""

import platform
import subprocess

import pytest

import pgpyt
from pgpyt.bins import postgres
from pgpyt.libpq import LibpqError


def _create_node(create_pg, **conf):
    """A stopped node with the extension installed, so that each test can pick
    whether the library gets loaded via shared_preload_libraries or only after
    startup by calling the extension's functions."""
    node = create_pg()
    node.sql("CREATE EXTENSION test_shmem")
    node.stop()
    if conf:
        node.append_conf(**conf)
    return node


def test_shared_preload_libraries(create_pg):
    node = _create_node(create_pg, shared_preload_libraries="test_shmem")
    node.start()

    # When loaded via shared_preload_libraries, whether the attach callback
    # runs per backend depends on whether this is an EXEC_BACKEND build. Each
    # call must run in its own backend for that, hence sql_oneshot().
    exec_backend = node.sql("SHOW debug_exec_backend") == "on"
    attach_count1 = node.sql_oneshot("SELECT get_test_shmem_attach_count()")
    attach_count2 = node.sql_oneshot("SELECT get_test_shmem_attach_count()")
    if exec_backend:
        assert attach_count2 > attach_count1, (
            "attach callback is called in each backend when loaded via"
            " shared_preload_libraries"
        )
    else:
        assert attach_count1 == 0 and attach_count2 == 0, (
            "attach callback is not called when loaded via shared_preload_libraries"
        )


def test_allocate_after_startup(create_pg):
    node = _create_node(create_pg)
    node.start()

    # The first call after startup loads the library and initializes the shmem
    # area; a call in a new backend must then increment the attach counter.
    attach_count1 = node.sql_oneshot("SELECT get_test_shmem_attach_count()")
    attach_count2 = node.sql_oneshot("SELECT get_test_shmem_attach_count()")
    assert attach_count2 > attach_count1, "attach callback is called in each backend"

    # Allocate another shmem area, after the library has been loaded, and
    # attach to it again.
    assert (
        node.sql("SELECT test_shmem_register('test_shmem after startup', 20, 1)") == 0
    )
    assert (
        node.sql("SELECT test_shmem_register('test_shmem after startup', 20, 2)") == 1
    )

    with pytest.raises(
        LibpqError,
        match='shared memory struct "test_shmem after startup" was created with'
        " different size: existing 20, requested 25",
    ):
        node.sql("SELECT test_shmem_register('test_shmem after startup', 25, 3)")

    # -1 is SHMEM_ATTACH_UNKNOWN_SIZE
    assert (
        node.sql("SELECT test_shmem_register('test_shmem after startup', -1, 4)") == 2
    )

    with pytest.raises(
        LibpqError,
        match='cannot attach to shared memory struct "test_shmem missing area"'
        " because it does not exist",
    ):
        node.sql("SELECT test_shmem_register('test_shmem missing area', -1, 5)")


@pgpyt.require_injection_points()
def test_init_failure(create_pg):
    node = _create_node(create_pg)
    node.start()
    node.sql_batch(
        "CREATE EXTENSION injection_points",
        "SELECT injection_points_attach('test-shmem-init', 'error')",
    )

    # Loading the library hits the injected error in the init callback.
    with pytest.raises(
        LibpqError, match="error triggered for injection point test-shmem-init"
    ):
        node.sql("SELECT get_test_shmem_attach_count()")
    node.sql("SELECT injection_points_detach('test-shmem-init')")

    # The error leaves the shared memory area in a broken state, so
    # initializing or attaching it fails until the server is restarted.
    with pytest.raises(LibpqError, match="cannot attach to shared memory"):
        node.sql("SELECT get_test_shmem_attach_count()")


def test_out_of_shared_memory(create_pg):
    # Huge pages round up the main shared memory segment, which can leave more
    # unused space than the request below.
    node = _create_node(create_pg, huge_pages=False)
    node.start()

    # Make the request larger than the memory reserved for after-startup
    # requests.
    node.sql("SET test_shmem.area_size = '128kB'")
    with pytest.raises(LibpqError, match="not enough shared memory"):
        node.sql("SELECT get_test_shmem_attach_count()")

    # Since only one area was requested, it gets cleaned up on allocation
    # failure, so a smaller request succeeds in the same session.
    node.sql("SET test_shmem.area_size = default")
    node.sql("SELECT get_test_shmem_attach_count()")


# Single-user mode fails on permission checks with privileged accounts on
# Windows.
@pytest.mark.skipif(
    platform.system() == "Windows",
    reason="single-user test is not supported by this platform",
)
def test_single_user_mode(create_pg):
    node = _create_node(create_pg)

    def single(queries, *extra_args, **kwargs):
        return postgres(
            "--single",
            "-F",
            "-c",
            "exit_on_error=true",
            "-D",
            node.datadir,
            *extra_args,
            "postgres",
            input=queries,
            encoding="utf-8",
            **kwargs,
        )

    # get_test_shmem_attach_count() loads the library and allocates the area.
    single("SELECT get_test_shmem_attach_count();\n")

    single(
        "-- allocate\n"
        "SELECT test_shmem_register('test_shmem after startup', 25, 1);\n"
        "-- attach\n"
        "SELECT test_shmem_register('test_shmem after startup', 25, 2);\n"
        "-- attach with SHMEM_ATTACH_UNKNOWN_SIZE\n"
        "SELECT test_shmem_register('test_shmem after startup', -1, 3);\n"
    )

    # The after-startup tests cover a SHMEM_ATTACH_UNKNOWN_SIZE request for a
    # nonexistent area too, but at startup it is rejected differently.
    result = single(
        "",
        "-c",
        "shared_preload_libraries=test_shmem",
        "-c",
        "test_shmem.area_size=-1",
        check=False,
        stderr=subprocess.PIPE,
    )
    assert result.returncode != 0, (
        "unknown-size request during single-user startup is rejected"
    )
    assert "SHMEM_ATTACH_UNKNOWN_SIZE cannot be used during startup" in result.stderr
