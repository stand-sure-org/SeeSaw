"""Regenerate the published consumer schemas: ``uv run python -m seesaw.contracts contracts``."""

import sys
from pathlib import Path

from seesaw.contracts.derive import write_published

for written in write_published(Path(sys.argv[1] if len(sys.argv) > 1 else "contracts")):
    print(written)
