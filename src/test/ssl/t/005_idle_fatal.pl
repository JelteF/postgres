
# Copyright (c) 2026, PostgreSQL Global Development Group

# Check that a FATAL error sent to an idle TCP connection reaches the client,
# both with and without SSL.
#
# On Windows, the client's TCP stack discards unread data when it receives a
# reset, so this depends on the backend closing its socket gracefully and on
# libpq reading pending input before sending its next query.  Doing that
# through TLS adds the close_notify exchange to the mix, so test it
# separately for each protocol version, as TLS 1.3 handles closure
# differently than TLS 1.2.
#
# The unencrypted case is tested here too, because most other tests use Unix
# sockets when those are available, even on Windows.

use strict;
use warnings FATAL => 'all';
use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;

use FindBin;
use lib $FindBin::RealBin;

use SSL::Server;

if ($ENV{with_ssl} ne 'openssl')
{
	plan skip_all => 'OpenSSL not supported by this build';
}
if (!$ENV{PG_TEST_EXTRA} || $ENV{PG_TEST_EXTRA} !~ /\bssl\b/)
{
	plan skip_all =>
	  'Potentially unsafe test SSL not enabled in PG_TEST_EXTRA';
}

my $ssl_server = SSL::Server->new();

my $SERVERHOSTADDR = '127.0.0.1';
my $SERVERHOSTCIDR = '127.0.0.1/32';

my $node = PostgreSQL::Test::Cluster->new('primary');
$node->init;

# PGHOST is enforced here to set up the node, subsequent connections
# will use a dedicated connection string.
$ENV{PGHOST} = $node->host;
$ENV{PGPORT} = $node->port;
$node->start;

$ssl_server->configure_test_server_for_ssl($node, $SERVERHOSTADDR,
	$SERVERHOSTCIDR, 'trust');
$ssl_server->switch_server_cert($node, certfile => 'server-cn-only');

# The pg_hba.conf set up above only allows SSL connections over TCP
$node->append_conf('pg_hba.conf',
	"hostnossl trustdb all $SERVERHOSTCIDR trust");
$node->reload;

my $connstr =
	"sslkey=invalid sslcert=invalid sslrootcert=ssl/root+server_ca.crt "
  . "sslcrl=invalid sslcrldir=invalid dbname=trustdb "
  . "hostaddr=$SERVERHOSTADDR host=localhost user=ssltestuser";

# Setup to run before the backend is terminated, and the command to run after
my %tests = (
	'query' => [ '', 'SELECT 1;' ],

	# libpq's large object functions don't send their commands in the same way
	# as regular queries.  To make sure that \lo_unlink doesn't need to run any
	# regular queries itself, it's used in an existing transaction and libpq's
	# lookup of the large object functions is done in advance.
	'large object' =>
	  [ "BEGIN;\nSELECT lo_create(1);\n\\lo_unlink 1\n", '\lo_unlink 2' ],

	# psql itself reads from the socket after running a command, which would
	# hide it if libpq doesn't.  So pipeline mode is entered in advance, and
	# the query is too long for libpq to only buffer it.
	'pipeline' => [
		"\\startpipeline\n",
		"SELECT '" . ('x' x 10000) . "' \\bind \\sendpipeline\n\\endpipeline"
	]);

foreach my $version ('no SSL', 'TLSv1.2', 'TLSv1.3')
{
	my $version_connstr =
	  $version eq 'no SSL'
	  ? "$connstr sslmode=disable"
	  : "$connstr sslmode=require ssl_min_protocol_version=$version "
	  . "ssl_max_protocol_version=$version";

	foreach my $type (sort keys %tests)
	{
		my ($setup, $command) = @{ $tests{$type} };
		my $timeout =
		  IPC::Run::timer($PostgreSQL::Test::Utils::timeout_default);
		my ($stdin, $stdout, $stderr) = ('', '', '');
		my $psql = IPC::Run::start(
			[
				'psql', '--no-psqlrc', '--quiet', '--no-align',
				'--tuples-only',
				'--file' => '-',
				'--dbname' => $version_connstr
			],
			'<' => \$stdin,
			'>' => \$stdout,
			'2>' => \$stderr,
			$timeout);

		$stdin .=
		  "SELECT pid || ':' || coalesce(version, 'no SSL') FROM pg_stat_ssl WHERE pid = pg_backend_pid();\n";
		$stdin .= "$setup\\echo setup done\n";
		pump_until($psql, $timeout, \$stdout, qr/^setup done[\r\n]/m);
		my ($pid, $used_version) = $stdout =~ /^(\d+):([^\r\n]+)/m;
		is($used_version, $version,
			"$version, $type: connection uses $version");

		$node->safe_psql(
			'trustdb',
			"SELECT pg_terminate_backend($pid, 180000)",
			connstr => $connstr);

		# The final query makes psql notice that the connection is gone
		$stdin .= "$command\nSELECT 1;\n";
		pump_until($psql, $timeout, \$stderr,
			qr/connection to server was lost/);
		$psql->finish;
		like(
			$stderr,
			qr/FATAL:  terminating connection due to administrator command/,
			"$version, $type: FATAL while idle is reported");
	}
}

done_testing();
