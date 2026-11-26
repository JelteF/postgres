/*-------------------------------------------------------------------------
 *
 * ssl_slow_connect.c
 *		Test client that connects asynchronously, sleeping before each call
 *		to PQconnectPoll().
 *
 * This imitates an application with a busy event loop: the steps of
 * connection establishment get spread out in time, most importantly the
 * end of the TLS handshake and the sending of the startup packet.
 *
 * Portions Copyright (c) 1996-2026, PostgreSQL Global Development Group
 * Portions Copyright (c) 1994, Regents of the University of California
 *
 * IDENTIFICATION
 *		src/test/ssl/ssl_slow_connect.c
 *
 *-------------------------------------------------------------------------
 */

#include "postgres_fe.h"

#include "libpq-fe.h"

int
main(int argc, char *argv[])
{
	PGconn	   *conn;
	long		delay_us;

	if (argc != 3)
	{
		fprintf(stderr, "usage: %s DELAY_MS CONNINFO\n", argv[0]);
		return 2;
	}
	delay_us = atol(argv[1]) * 1000L;

	conn = PQconnectStart(argv[2]);
	if (conn == NULL)
	{
		fprintf(stderr, "out of memory\n");
		return 2;
	}

	while (PQstatus(conn) != CONNECTION_BAD)
	{
		PostgresPollingStatusType res;

		pg_usleep(delay_us);
		res = PQconnectPoll(conn);
		if (res == PGRES_POLLING_OK)
		{
			printf("connected\n");
			PQfinish(conn);
			return 0;
		}
		if (res == PGRES_POLLING_FAILED)
			break;
	}

	fprintf(stderr, "%s", PQerrorMessage(conn));
	PQfinish(conn);
	return 1;
}
