"""Shared test fixtures. No real network or database access occurs in tests."""

import os
import sys
from pathlib import Path

# Ensure the backend package root is importable (providers, main, etc.)
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# Make sure no accidental real keys leak into provider adapters during tests.
for _k in ("RAPIDAPI_KEY", "SEARCHAPI_KEY", "SERPER_API_KEY", "ENABLE_SCRAPER"):
    os.environ.pop(_k, None)
