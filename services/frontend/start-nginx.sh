#!/bin/sh
set -eu

EDGE_INTERNAL_PRIMARY_TOKEN="$(
  printf '%s' "${EDGE_INTERNAL_TOKEN:-}" \
    | sed 's/,.*$//; s/^[[:space:]]*//; s/[[:space:]]*$//'
)"
export EDGE_INTERNAL_PRIMARY_TOKEN

exec /docker-entrypoint.sh "$@"
