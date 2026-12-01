
# Copyright (c) 2026, PostgreSQL Global Development Group

# Check that a client which keeps sending while the server closes the
# connection still receives the server's final error message.
#
# Data arriving at a socket the backend has already closed makes the server's
# OS answer with a reset, and a Windows client then loses everything it hasn't
# read yet.  client_connection_linger_timeout makes the backend keep reading
# for a while after it has sent its error, so no reset is sent.
#
# A raw socket is used instead of libpq, because the test needs to control
# exactly when the client sends and when it reads: the error has to be
# sitting unread in the client's receive buffer while more data is sent.

use strict;
use warnings FATAL => 'all';
use IO::Select;
use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;
use Time::HiRes qw(usleep);

my $node = PostgreSQL::Test::Cluster->new('primary');
$node->init;
$node->append_conf('postgresql.conf',
	"client_connection_linger_timeout = '$ENV{PG_TEST_LINGER_TIMEOUT}'");
$node->start;

if (!$node->raw_connect_works())
{
	plan skip_all => "this test requires working raw_connect()";
}

# Writing to a connection the server already closed raises SIGPIPE on
# non-Windows platforms.  The failing send is the scenario being tested, so
# it must not kill the test.
local $SIG{PIPE} = 'IGNORE';

my $sock = $node->raw_connect();

# A v3 startup packet without any parameters.  The server rejects it because
# no user name is specified, which doesn't depend on pg_hba.conf, so this
# works no matter which authentication method the platform's tests use.
$sock->send(pack("Nnn", 9, 3, 0) . "\0");

# Wait for the error to arrive, without reading it.
IO::Select->new($sock)->can_read($PostgreSQL::Test::Utils::timeout_default)
  or die "timed out waiting for the server's response";

# Keep sending for a while.  Being readable only tells us the error has
# arrived, not that the backend has closed its socket already, so a single
# send could still be received normally even without lingering.  Sending
# repeatedly for a second makes sure that some of the data arrives after the
# backend would have been gone.  Errors are ignored, since without lingering
# the sends are expected to start failing.
for (1 .. 10)
{
	$sock->send("x" x 16);
	usleep(100_000);
}

my $response = '';
while (1)
{
	my $nread = sysread($sock, my $chunk, 8192);
	if (!defined $nread)
	{
		diag "reading the server's response failed: $!";
		last;
	}
	last if $nread == 0;
	$response .= $chunk;
}
$sock->close();

like(
	$response,
	qr/no PostgreSQL user name specified in startup packet/,
	'error is received by a client that sent data after it arrived');

done_testing();
