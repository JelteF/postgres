
# Copyright (c) 2026, PostgreSQL Global Development Group

# Check that libpq reports the reason when the server rejects a client
# certificate over TLS 1.3.
#
# With TLS 1.3 the client considers the handshake complete before the server
# has verified the client certificate, so libpq sends its startup packet right
# away.  The server meanwhile rejects the certificate, sends an alert and
# closes the connection.  If the startup packet arrives after that, the
# server's OS answers it with a reset, and a Windows client then loses the
# alert it hasn't read yet.  client_connection_linger_timeout makes the
# backend read and discard the startup packet instead.
#
# Whether the startup packet arrives too late is a race, so the connection
# attempt is repeated a number of times.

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
$node->append_conf('postgresql.conf',
	"client_connection_linger_timeout = '$ENV{PG_TEST_LINGER_TIMEOUT}'");

# PGHOST is enforced here to set up the node, subsequent connections
# will use a dedicated connection string.
$ENV{PGHOST} = $node->host;
$ENV{PGPORT} = $node->port;
$node->start;

$ssl_server->configure_test_server_for_ssl($node, $SERVERHOSTADDR,
	$SERVERHOSTCIDR, 'trust');
$ssl_server->switch_server_cert($node, certfile => 'server-cn-only');

my $connstr =
	"sslrootcert=ssl/root+server_ca.crt sslcrl=invalid sslcrldir=invalid "
  . "sslmode=require dbname=certdb user=ssltestuser "
  . "hostaddr=$SERVERHOSTADDR host=localhost "
  . "ssl_min_protocol_version=TLSv1.3 ssl_max_protocol_version=TLSv1.3 "
  . "sslcert=ssl/client-revoked.crt "
  . $ssl_server->sslkey('client-revoked.key');

foreach my $i (1 .. 20)
{
	$node->connect_fails(
		$connstr,
		"revoked client cert over TLS 1.3, attempt $i",
		expected_stderr =>
		  qr!SSL error: (ssl[a-z0-9/]*|tls) alert certificate revoked!);
}

# Do the same with a client that takes its time between the steps of
# connection establishment, like an application with a busy event loop would.
# That way the startup packet is sent well after the server has closed the
# connection.
foreach my $i (1 .. 10)
{
	my ($stdout, $stderr) = ('', '');
	IPC::Run::run([ 'ssl_slow_connect', '50', $connstr ],
		'>' => \$stdout,
		'2>' => \$stderr);
	like(
		$stderr,
		qr!SSL error: (ssl[a-z0-9/]*|tls) alert certificate revoked!,
		"revoked client cert over TLS 1.3 with slow client, attempt $i");
}

done_testing();
