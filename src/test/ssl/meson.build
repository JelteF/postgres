# Copyright (c) 2022-2026, PostgreSQL Global Development Group

ssl_slow_connect_sources = files(
  'ssl_slow_connect.c',
)

if host_system == 'windows'
  ssl_slow_connect_sources += rc_bin_gen.process(win32ver_rc, extra_args: [
    '--NAME', 'ssl_slow_connect',
    '--FILEDESC', 'ssl_slow_connect - test client that connects slowly',])
endif

ssl_slow_connect = executable('ssl_slow_connect',
  ssl_slow_connect_sources,
  dependencies: [frontend_code, libpq],
  kwargs: default_bin_args + {
    'install': false,
  },
)
testprep_targets += ssl_slow_connect

tests += {
  'name': 'ssl',
  'sd': meson.current_source_dir(),
  'bd': meson.current_build_dir(),
  'tap': {
    'env': {
      'with_ssl': ssl_library,
      'OPENSSL': openssl.found() ? openssl.full_path() : '',
    },
    'deps': [ssl_slow_connect],
    'tests': [
      't/001_ssltests.pl',
      't/002_scram.pl',
      't/003_sslinfo.pl',
      't/004_sni.pl',
      't/005_idle_fatal.pl',
      't/006_linger.pl',
    ],
  },
}
