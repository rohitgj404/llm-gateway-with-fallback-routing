"""Run an in-memory Redis server for local development.

The gateway only needs Redis for rate-limit buckets and budget counters. This
script serves the Redis protocol from fakeredis, so you can run the gateway on
a machine without Docker or a Redis install.

    python scripts/dev_redis.py --port 6379

State is lost when the process exits. Requires the dev extras:
``pip install -r requirements-dev.txt``.
"""

from __future__ import annotations

import argparse
import sys


def main() -> None:
    parser = argparse.ArgumentParser(description="In-memory Redis for local development")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6379)
    args = parser.parse_args()

    try:
        from fakeredis import TcpFakeServer
    except ImportError:
        sys.exit("fakeredis is missing. Run: pip install -r requirements-dev.txt")

    print(f"fake redis listening on redis://{args.host}:{args.port}/0", flush=True)
    TcpFakeServer((args.host, args.port)).serve_forever()


if __name__ == "__main__":
    main()
