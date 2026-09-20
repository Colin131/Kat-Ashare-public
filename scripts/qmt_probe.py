"""Retired compatibility entry point for the external xtquant probe.

It is deliberately side-effect free. Full-QMT bridge health is checked by the
repository bridge worker and canonical synchronizer.
"""

from __future__ import annotations


STATUS = "MINIQMT_INTERFACE_RETIRED"


def main() -> int:
    print(STATUS)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
