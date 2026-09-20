"""Retired compatibility entry point for the former dual-source comparison.

Historical reconciliation artifacts remain immutable. The live system no
longer accepts a miniQMT snapshot or fallback.
"""

from __future__ import annotations


STATUS = "MINIQMT_INTERFACE_RETIRED"


def main() -> int:
    print(STATUS)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
