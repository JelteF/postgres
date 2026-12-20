use strict;
use warnings FATAL => 'all';
use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;
use Time::HiRes qw(time);
use IPC::Run;

my $node = PostgreSQL::Test::Cluster->new('bench');
$node->init;
$node->start;

sub bench
{
	my ($name, $n, $code) = @_;
	my @t;
	for (1 .. $n)
	{
		my $s = time;
		$code->();
		push @t, (time - $s) * 1000;
	}
	@t = sort { $a <=> $b } @t;
	diag sprintf("%-40s median %7.3f ms   min %7.3f ms",
		$name, $t[ int(@t / 2) ], $t[0]);
}

my $cmd = [
	$node->installed_command('psql'), '--no-psqlrc', '--no-align',
	'--tuples-only', '--quiet', '--dbname', $node->connstr('postgres')
];
bench('IPC::Run::run psql (poll attempt)', 100, sub {
	my ($out, $err);
	IPC::Run::run $cmd, '<', \"SELECT 1", '>', \$out, '2>', \$err;
});
bench('safe_psql', 100, sub { $node->safe_psql('postgres', 'SELECT 1') });
bench('poll_query_until, true at once', 100,
	sub { $node->poll_query_until('postgres', 'SELECT true') });
my $bg = $node->background_psql('postgres');
bench('background_psql->query_safe', 200, sub { $bg->query_safe('SELECT 1') });
$bg->quit;

ok(1);
done_testing();
