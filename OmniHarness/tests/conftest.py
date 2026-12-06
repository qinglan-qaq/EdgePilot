"""Test environment defaults.

The production sync gateway fails closed without an auth token and requires a
persistent database path.  Unit tests exercise both explicitly; this file makes
the default dev gateway importable and keeps every unauthenticated test
intentional rather than accidental.
"""

import os

os.environ.setdefault("HARNESS_SYNC_DB", ":memory:")
os.environ.setdefault("HARNESS_ALLOW_INSECURE", "1")
