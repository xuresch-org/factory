#!/usr/bin/env bash
# The repo's checks. Exit 0 only when the branch is fit to review.
#
# The gate runs this script from the main checkout with the job's worktree as
# the working directory. Keep it fast, deterministic and non-interactive: no
# watch modes, no prompts, nothing that rewrites files.
#
# The gate sets FACTORY_GATE (round | merge) and FACTORY_BASE_REF. A repo with
# slow checks may skip the ones a round's diff can't affect, using
# `git diff --name-only "$FACTORY_BASE_REF"...HEAD`; on merge, and when the
# variables are unset (a manual run), run everything.
#
# With gate_reuse_builder enabled, heavy and the round gate can set
# FACTORY_PASSED_COMMIT to a full passing ancestor with the same base and
# checks script. Only .md paths differ between that commit and HEAD. If code
# does not read Markdown, you can run `git diff --check "$FACTORY_PASSED_COMMIT" HEAD`
# and your Markdown checks. Run the full checks when the variable is unset.
#
# INSTALL.md replaces the line below with this project's real commands, e.g.:
#
#   npm ci --prefer-offline
#   npm run lint
#   npm run typecheck
#   npm test -- --run
#   npm run build
set -euo pipefail
# Shared with the builders: the project's build settings and caches.
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/env.sh"

echo "factory/checks.sh has no checks yet. Add this repo's test, lint, typecheck and build commands." >&2
exit 1
