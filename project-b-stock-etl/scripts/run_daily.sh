#!/bin/bash
set -euo pipefail

# Always run from the project root (launchd does NOT guarantee working directory)
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

# Activate venv
source ".venv/bin/activate"

# Run the daily job and log everything (stdout + stderr)
mkdir -p logs
python -m src.jobs.run_daily >> "logs/run_daily.log" 2>&1
