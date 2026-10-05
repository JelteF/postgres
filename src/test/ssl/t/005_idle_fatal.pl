
# Copyright (c) 2026, PostgreSQL Global Development Group

# Check that a FATAL error sent to an idle TCP connection reaches the client,
# both with and without SSL.
#
# On Windows, the client's TCP stack discards unread data when it receives a
# reset, so this depends on the backend closing its socket gracefully and on
# libpq reading pending input before sending anything.  Doing that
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

# Commands to run after the backend is terminated
my %tests = (
	'query' => 'SELECT 1;',

	# Too long to be sent at once, so libpq already notices that the connection
	# is broken while it's still sending.
	'long query' => "SELECT '"
	  . ('x' x 10000)
	  . "' || \$1 \\bind '"
	  . ('y' x 10000) . "' \\g");

foreach my $version ('no SSL', 'TLSv1.2', 'TLSv1.3')
{
	my $version_connstr =
	  $version eq 'no SSL'
	  ? "$connstr sslmode=disable"
	  : "$connstr sslmode=require ssl_min_protocol_version=$version "
	  . "ssl_max_protocol_version=$version";

	# The OpenSSL library or its configuration might not allow this version
	my ($ret, undef, $err) = $node->psql(
		'trustdb', 'SELECT 1',
		connstr => $version_connstr,
		on_error_stop => 0);
	if ($ret != 0 && $err =~ /protocol version|unsupported protocol/)
	{
		note "skipping $version: $err";
		next;
	}

	foreach my $type (sort keys %tests)
	{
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
		pump_until($psql, $timeout, \$stdout, qr/^\d+:[^\r\n]+[\r\n]/m);
		my ($pid, $used_version) = $stdout =~ /^(\d+):([^\r\n]+)/m;
		is($used_version, $version,
			"$version, $type: connection uses $version");

		$node->safe_psql(
			'trustdb',
			"SELECT pg_terminate_backend($pid, 180000)",
			connstr => $connstr);

		# The final query makes psql notice that the connection is gone
		$stdin .= "$tests{$type}\nSELECT 1;\n";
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
