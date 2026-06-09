# Copyright (c) 2024-2026, PostgreSQL Global Development Group

tests += {
  'name': 'test_autovacuum',
  'sd': meson.current_source_dir(),
  'bd': meson.current_build_dir(),
  'pytest': {
    'env': {
       'enable_injection_points': get_option('injection_points') ? 'yes' : 'no',
    },
    'tests': [
      'pyt/test_001_parallel_autovacuum.py',
    ],
  },
  'tap': {
    'env': {
       'enable_injection_points': get_option('injection_points') ? 'yes' : 'no',
    },
    'tests': [
      't/002_toast_relopts.pl',
    ],
  },
}
