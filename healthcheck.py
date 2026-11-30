#!/usr/bin/env python3
"""Container healthcheck for ip-sync.

The sync loop rewrites HEARTBEAT_FILE after every cycle. If the file is missing
or older than a few intervals, the container is considered unhealthy, which
makes `docker ps` show the problem instead of silently sitting on a dead loop.
"""

from __future__ import annotations

import os
import sys
import time

DEFAULT_INTERVAL_SECONDS = 300.0
MIN_MAX_AGE_SECONDS = 120.0


def main() -> int:
    path = os.getenv("HEARTBEAT_FILE") or "/tmp/ip-sync.heartbeat"
    try:
        interval = float(os.getenv("CHECK_INTERVAL_SECONDS") or DEFAULT_INTERVAL_SECONDS)
    except ValueError:
        interval = DEFAULT_INTERVAL_SECONDS
    interval = max(interval, 1.0)

    max_age = max(3.0 * interval, MIN_MAX_AGE_SECONDS)

    try:
        age = time.time() - os.path.getmtime(path)
    except OSError as exc:
        print(f"unhealthy: cannot read heartbeat {path}: {exc}")
        return 1

    if age > max_age:
        print(f"unhealthy: last successful cycle was {age:.0f}s ago (limit {max_age:.0f}s)")
        return 1

    print(f"healthy: last successful cycle was {age:.0f}s ago")
    return 0


if __name__ == "__main__":
    sys.exit(main())
