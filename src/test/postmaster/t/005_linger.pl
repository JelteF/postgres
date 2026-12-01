
# Copyright (c) 2026, PostgreSQL Global Development Group

# Check that a client which keeps sending while the server closes the
# connection still receives the server's final error message.
#
# Data arriving at a socket the backend has already closed makes the server's
# OS answer with a reset, and a Windows client then loses everything it hasn't
# read yet.  client_connection_linger_timeout makes the backend keep reading
# for a while after it has sent its error, so no reset is sent.
#
# This is tested using COPY FROM STDIN.  The backend is terminated while psql
# is waiting for COPY data on its stdin.  libpq doesn't look at the socket
# while it's buffering COPY data, so psql only finds out about the FATAL when
# it asks for the result of the COPY, which is after it has sent the data and
# the end-of-copy marker to the terminated backend.

use strict;
use warnings FATAL => 'all';
use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;

my $node = PostgreSQL::Test::Cluster->new('primary');
$node->init;
$node->append_conf('postgresql.conf',
	"client_connection_linger_timeout = '$ENV{PG_TEST_LINGER_TIMEOUT}'");
$node->start;

$node->safe_psql('postgres', 'CREATE TABLE linger_copy (a int)');

my $timeout = IPC::Run::timer($PostgreSQL::Test::Utils::timeout_default);
my ($stdin, $stdout, $stderr) = ('', '', '');
my $psql = IPC::Run::start(
	[
		'psql', '--no-psqlrc', '--quiet', '--no-align', '--tuples-only',
		'--file' => '-',
		'--dbname' => $node->connstr('postgres')
	],
	'<' => \$stdin,
	'>' => \$stdout,
	'2>' => \$stderr,
	$timeout);

$stdin .= "SELECT pg_backend_pid();\n";
pump_until($psql, $timeout, \$stdout, qr/[[:digit:]]+[\r\n]$/m);
my $pid = $stdout;
chomp $pid;

$stdin .= "COPY linger_copy FROM STDIN;\n";
$psql->pump_nb;
$node->poll_query_until('postgres',
	"SELECT wait_event = 'ClientRead' AND query LIKE 'COPY%' FROM pg_stat_activity WHERE pid = $pid"
) or die "timed out waiting for COPY to start";

# pg_terminate_backend()'s timeout argument can't be used to wait for the
# backend to be gone, because the backend only exits once it's done
# lingering, which is after psql has closed the connection.  So wait for the
# FATAL to show up in the log instead.
my $log_offset = -s $node->logfile;
$node->safe_psql('postgres', "SELECT pg_terminate_backend($pid)");
$node->wait_for_log(
	qr/FATAL:  terminating connection due to administrator command/,
	$log_offset);

$stdin .= "1\n2\n\\.\n";
pump_until($psql, $timeout, \$stderr, qr/connection to server was lost/);
$psql->finish;
like(
	$stderr,
	qr/FATAL:  terminating connection due to administrator command/,
	'FATAL is reported after sending COPY data');

done_testing();
