#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
exec "${ANYU_FRAMEWORK_PYTHON:-python3}" -B -m anyu_brain.embodiedagents_recipe "$@"
