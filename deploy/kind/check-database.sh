#!/usr/bin/env bash
# Shows that the running services use their own weak database users. Every attempt below must be refused.
set -euo pipefail

must_be_denied() { # deployment sql
  kubectl -n canary exec "deployment/$1" -- python -c '
import asyncio, os, sys
import asyncpg

async def main() -> None:
    connection = await asyncpg.connect(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    try:
        await connection.execute(sys.argv[1])
    except asyncpg.InsufficientPrivilegeError as error:
        print("ok:", await connection.fetchval("SELECT current_user"), "-", error)
    else:
        sys.exit("FAIL: allowed: " + sys.argv[1])

asyncio.run(main())' "$2"
}

must_be_denied canary-gateway "UPDATE platform SET stable_version = 'v3'"
must_be_denied canary-gateway "UPDATE rollouts SET status = 'promoted'"
must_be_denied canary-gateway "CREATE TABLE mine (id int)"
must_be_denied canary-controller "INSERT INTO labels VALUES ('x', 1)"
must_be_denied canary-controller "DROP TABLE labels"
