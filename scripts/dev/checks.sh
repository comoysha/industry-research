#!/usr/bin/env bash
set -euo pipefail
uv run --locked python -m compileall -q src tests
uv run --locked python -m unittest discover -s tests -p 'test_*.py' -v
