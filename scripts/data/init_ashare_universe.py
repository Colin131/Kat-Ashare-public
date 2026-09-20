#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Initialize KAT-Ashare universe files from the configured data router."""
from __future__ import annotations

from pathlib import Path

from ashare_router import AshareDataRouter, ROOT, write_universe


def main() -> int:
    router = AshareDataRouter.create()
    summary = write_universe(router, ROOT / "state" / "universe")
    print(
        "ASHARE_UNIVERSE_OK rows={universe_rows} mapped={industry_mapped} out={out}".format(
            out=ROOT / "state" / "universe",
            **summary,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
