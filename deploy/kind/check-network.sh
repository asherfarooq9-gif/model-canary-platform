#!/usr/bin/env bash
# Shows that the NetworkPolicies are enforced, not only stored. Allowed paths work, all others time out.
set -euo pipefail

connect() { # from-deployment host port
  kubectl -n canary exec "deployment/$1" -- python -c \
    "import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 3)" "$2" "$3" 2>/dev/null
}
must_work() { if connect "$@"; then echo "ok: $1 reaches $2"; else echo "FAIL: $1 cannot reach $2"; exit 1; fi; }
must_fail() { if connect "$@"; then echo "FAIL: $1 reaches $2"; exit 1; else echo "ok: $1 is blocked from $2"; fi; }

must_work canary-gateway canary-model-v1 80
must_work canary-gateway canary-postgres 5432
must_work canary-controller canary-postgres 5432
must_fail canary-controller canary-model-v1 80
# IP addresses, so that a blocked name lookup cannot be mistaken for a blocked connection.
model_ip="$(kubectl -n canary get service canary-model-v2 -o jsonpath='{.spec.clusterIP}')"
database_ip="$(kubectl -n canary get pod canary-postgres-0 -o jsonpath='{.status.podIP}')"
must_fail canary-model-v1 "$model_ip" 80
must_fail canary-model-v1 "$database_ip" 5432
