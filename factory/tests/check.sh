#!/usr/bin/env bash
# Run this repository's test suites locally or in CI.
# Usage: factory/tests/check.sh [shell [--shard INDEX TOTAL] | python | node]
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
mkdir "$scratch/home"

# Keep local agent settings, Git configuration, and credentials out of the tests.
env -i PATH="$PATH" HOME="$scratch/home" TMPDIR="$scratch" \
  LC_ALL=C PYTHONDONTWRITEBYTECODE=1 bash -e -c '
  shell_tests() {
    factory/tests/run.sh "$@"
  }

  python_tests() {
    python3 -m unittest discover -s factory/tests -p "test_*.py"
  }

  node_tests() {
    node --test factory/tests/job_summary.node.js factory/tests/cost-aggregation.node.js
    node factory/tests/dashboard-verdicts.mjs
    node factory/tests/subscription-views.mjs
  }

  case "$#:${1:-}" in
    0:) shell_tests; python_tests; node_tests ;;
    *:shell) shift; shell_tests "$@" ;;
    1:python) python_tests ;;
    1:node) node_tests ;;
    *)
      echo "Usage: $0 [shell [--shard INDEX TOTAL] | python | node]" >&2
      exit 2
      ;;
  esac
' "$0" "$@"
