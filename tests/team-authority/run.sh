#!/usr/bin/env bash
set -euo pipefail

if [[ "${DEMO_ATOMIC_GATE:-}" != 1 || "${BASEHARBOR_TARGET:-}" != "atomic-${BASEHARBOR_TEST_RUNTIME:-}-team-authority" ]]; then
  echo "The team-authority gate requires its isolated atomic fixture." >&2
  exit 2
fi
bash "$DEMO_ROOT/tests/core-bootstrap.sh"
python3 -u "$DEMO_ROOT/tests/team-authority/scenario.py"
