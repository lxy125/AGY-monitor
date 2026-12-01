"""Module runner for `python -m agy_monitor`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
