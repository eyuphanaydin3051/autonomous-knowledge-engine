"""Entry point: `python ake.py {init|check|run|serve}`."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "core"))

from ake.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
