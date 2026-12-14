#!/usr/bin/env bash
set -euo pipefail

if [[ "${DEMO_ATOMIC_GATE:-}" == 1 ]]; then
  bash "$DEMO_ROOT/tests/core-bootstrap.sh"
fi
python3 "$DEMO_ROOT/tests/team-authority/scenario.py"
