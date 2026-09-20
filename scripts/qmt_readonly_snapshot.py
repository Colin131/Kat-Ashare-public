"""Retired compatibility entry point for the former miniQMT interface.

The active KAT-Ashare broker-fact path is the full-QMT built-in read-only
exporter. This module imports no broker library, reads no credentials, opens no
connection, and performs no filesystem write.
"""

from __future__ import annotations


STATUS = "MINIQMT_INTERFACE_RETIRED"


def main() -> int:
    print(STATUS)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
